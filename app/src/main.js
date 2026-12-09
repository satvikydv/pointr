import { parseVoiceCommand, voiceToQuery, looksLikeDraftEdit } from './voice-command.js';
import { createExplainSession } from './explain-session.js';
import { createStoryboardStage, shapeGeometry, focusRect, rectsOverlap } from './storyboard-stage.js';
import { createWhiteboard, usesBoard } from './whiteboard.js';

const { listen } = window.__TAURI__.event;
const { invoke } = window.__TAURI__.core;
const { Window } = window.__TAURI__.window;

// Backend URL + client key come from Rust (app/src-tauri/src/api_config.rs),
// which picks local vs. prod at compile time from POINTR_ENV in its own
// .env — JS has no build step of its own, so it just follows whatever this
// particular build was compiled for instead of keeping a second switch here.
const { base_url: API_BASE_URL, client_key: CLIENT_KEY } = await invoke('get_api_config');
const API_HEADERS = { "Content-Type": "application/json", "X-Pointr-Client-Key": CLIENT_KEY };

const container = document.getElementById('overlay-container');
const img = document.getElementById('screenshot-img');
const selectionBox = document.getElementById('selection-box');
const selectionLabel = document.getElementById('selection-label');
const toolbar = document.getElementById('toolbar');
const btnCancel = document.getElementById('btn-cancel');
const btnSubmit = document.getElementById('btn-submit');
const queryInput = document.getElementById('query-input');
const loadingIndicator = document.getElementById('loading-indicator');
const loadingLabel = document.getElementById('loading-label');
const directQueryBox = document.getElementById('direct-query-box');
const directQueryInput = document.getElementById('direct-query-input');
const btnHistory = document.getElementById('btn-history');
const errorToast = document.getElementById('error-toast');
const errorMessage = document.getElementById('error-message');
const errorClose = document.getElementById('error-close');

let errorTimer = null;

// Unlike the alert() this replaced, the toast doesn't block — so whatever
// should happen once the user's done with it (typically hiding the window
// again) has to run from here, on close or timeout, not right after the
// call that raised it.
function showError(message, onDismissed) {
    if (errorTimer) clearTimeout(errorTimer);
    errorMessage.textContent = message;
    errorToast.classList.remove('hidden');
    const dismiss = () => {
        errorToast.classList.add('hidden');
        if (onDismissed) onDismissed();
    };
    errorClose.onclick = () => {
        clearTimeout(errorTimer);
        dismiss();
    };
    errorTimer = setTimeout(dismiss, 6000);
}

/// Error toast over the transparent overlay, without changing the window:
/// no focus taken, stays click-through, no screenshot re-shown. Reported:
/// the whole overlay turned white behind a connection-error toast; the old
/// error paths were the only ones that took focus, turned click-through
/// off and (region flow) re-showed the full-screen frozen capture, so all
/// of that is gone. Esc (global shortcut) or the 6 s timeout closes it; the
/// close button is hidden since a click-through window can't receive the
/// click anyway.
/// Account and credit errors in words: the Rust side turns the backend's
/// 402/401/403 into OUT_OF_CREDITS:<reset time>, SIGN_IN_REQUIRED and
/// OWN_KEY_REQUIRED (commands/account.rs); requests sent from here carry
/// the backend's JSON instead. Anything else passes through unchanged.
function outOfCredits(text) {
    const m = text.match(/OUT_OF_CREDITS:(\S*)/) || text.match(/"out_of_credits".*?"resets_at":\s*"([^"]+)"/);
    return m ? { resetsAt: m[1] || null } : null;
}

function needsSignIn(text) {
    return /SIGN_IN_REQUIRED|"sign_in_required"|"invalid_token"/.test(text);
}

function friendlyError(message) {
    const text = String(message || '');
    const credits = outOfCredits(text);
    if (credits) {
        return `You've used today's free credits. They come back${resetPhrase(credits.resetsAt)}. To keep going now, add your own API key in Settings.`;
    }
    if (needsSignIn(text)) {
        return 'Sign in to Pointr in Settings, or add your own API key there, to keep going.';
    }
    if (/OWN_KEY_REQUIRED|"own_key_required"/.test(text)) {
        return 'Agent tasks need your own API key for now. Add one in Settings.';
    }
    if (/RATE_LIMITED|"rate_limited"/.test(text)) {
        return "That's a lot of requests in one minute. Wait a moment and try again.";
    }
    return text;
}

/// Headers for requests sent straight from here, with the Pointr account's
/// token when signed in (commands/account.rs account_bearer).
async function authedHeaders() {
    const bearer = await invoke('account_bearer').catch(() => null);
    return bearer ? { ...API_HEADERS, Authorization: bearer } : API_HEADERS;
}

async function showOverlayError(message, onDismissed = () => dismissOverlay()) {
    const appWindow = Window.getCurrent();
    loadingIndicator.classList.add('hidden');
    voicePill.classList.add('hidden');
    img.style.display = 'none';
    // Account errors get a box with the way out instead of a toast that
    // can't be clicked.
    const text = String(message || '');
    const credits = outOfCredits(text);
    if (credits) return showOutOfCredits(credits.resetsAt);
    if (needsSignIn(text)) return showSetupChoice();
    errorClose.classList.add('hidden');
    await appWindow.setIgnoreCursorEvents(true);
    await appWindow.show();
    await enableEscapeDismiss();
    showError(friendlyError(message), () => {
        errorClose.classList.remove('hidden');
        onDismissed();
    });
}

// Builds (or returns the existing) answer bubble: a small "POINTR" header
// plus a body span the streaming listener appends into. Kept as one helper
// so the stream-chunk listener and renderResponse never disagree on shape.
function getOrCreateTooltip() {
    let tooltip = document.getElementById('answer-tooltip');
    if (tooltip) return tooltip;

    tooltip = document.createElement('div');
    tooltip.id = 'answer-tooltip';
    tooltip.className = 'answer-tooltip';
    tooltip.innerHTML = `
        <div class="answer-header">
            <div class="avatar">
                <div class="dot"></div>
                <div class="speaking-orb">
                    <div class="orb-bloom"></div>
                    <div class="orb-core">
                        <div class="orb-swirl1"></div>
                        <div class="orb-swirl2"></div>
                        <div class="orb-nebula"></div>
                        <div class="orb-particle p1"></div>
                        <div class="orb-particle p2"></div>
                        <div class="orb-particle p3"></div>
                        <div class="orb-highlight"></div>
                    </div>
                </div>
            </div>
            <div class="label">Pointr</div>
        </div>
        <div class="answer-body"><span id="answer-text"></span><span id="answer-caret" class="answer-caret"></span></div>
    `;
    container.appendChild(tooltip);
    return tooltip;
}

let speakingTimer = null;
let ttsEndedUnlisten = null;
let speakingOnEnded = null;

// Swaps the header's plain dot for the animated "speaking" orb, synced to
// Rust's real `tts-ended` event (emitted from MediaPlayer's MediaEnded) —
// registered *before* speak_text is invoked so there's no race with a very
// short utterance finishing before the listener attaches. The word-count
// timer is now just a safety ceiling in case the event is ever missed
// (playback error swallowed, event lost), generous enough to never fire
// before real narration of that length would plausibly finish.
//
// `header` must be passed explicitly by the caller, not looked up here via a
// blind `.answer-header` selector — the normal answer tooltip's header and
// the storyboard bar's header both alias the same class and are BOTH always
// present in the DOM at once (the storyboard bar is just hidden via a CSS
// class, not removed), and the storyboard bar happens to appear first in
// document order. A blind selector silently toggled `.speaking` on the
// hidden storyboard header for every normal narrated answer — no visible
// effect, since it's not the one on screen — while storyboard mode's own
// header happened to be right by coincidence. Real bug, found live.
async function startSpeakingIndicator(text, onEnded, header) {
    stopSpeakingIndicator();
    if (!header) return;
    header.classList.add('speaking');
    speakingOnEnded = onEnded || null;

    try {
        ttsEndedUnlisten = await listen('tts-ended', () => finishSpeakingIndicator());
    } catch (e) {
        console.error('Failed to listen for tts-ended:', e);
    }

    const wordCount = text ? text.split(/\s+/).length : 0;
    const fallbackMs = Math.max(4000, (wordCount / 2.5) * 1000 * 2.5);
    speakingTimer = setTimeout(() => finishSpeakingIndicator(), fallbackMs);
}

// Natural end (real event or fallback timeout) — runs the caller's onEnded
// callback exactly once, unlike stopSpeakingIndicator() which is a hard stop
// (dismiss) with no callback.
function finishSpeakingIndicator() {
    const cb = speakingOnEnded;
    stopSpeakingIndicator();
    if (cb) cb();
}

function stopSpeakingIndicator() {
    if (speakingTimer) {
        clearTimeout(speakingTimer);
        speakingTimer = null;
    }
    if (ttsEndedUnlisten) {
        ttsEndedUnlisten();
        ttsEndedUnlisten = null;
    }
    speakingOnEnded = null;
    // Clears from whichever header(s) actually have it — both the tooltip's
    // and the storyboard bar's answer-header alias the same class, and only
    // one is ever actually marked speaking in practice, but this doesn't
    // need to guess which; querySelectorAll finds it regardless of caller.
    document.querySelectorAll('.answer-header.speaking').forEach((h) => h.classList.remove('speaking'));
}

let isDrawing = false;
let startX = 0;
let startY = 0;
let currentRect = null;
let closeTimer = null;
// 'region' = manual drag-to-crop flow (secondary hotkey, Ctrl+Alt+Shift+Space)
// 'direct' = single-press capture + ask-a-question flow (primary hotkey, Ctrl+Alt+Space)
let mode = 'region';

// Shared across both flows: tags each in-flight backend request so a stale
// one (superseded by a newer press/submission, or outlived by a manual
// dismiss) can be told apart from the current one and ignored instead of
// resurrecting the overlay with old content (PRD §8: "second press should
// refresh capture... not stack a second overlay").
let activeRequestId = 0;

// Secondary hotkey: manual region-select flow. Shows the full screenshot and
// waits for the user to drag a crop box before doing anything.
listen('show-overlay', async (event) => {
    if (closeTimer) clearTimeout(closeTimer);
    mode = 'region';
    activeRequestId++;
    stopExplainSession();

    const appWindow = Window.getCurrent();
    await appWindow.setIgnoreCursorEvents(false);

    img.src = event.payload;
    resetSelection();
});

// Escape is normally just a DOM keydown listener (see bottom of file), but
// that depends on the webview actually holding OS keyboard focus — which is
// unreliable while the window is click-through (setIgnoreCursorEvents(true),
// used throughout answer display). These wrap a Rust-side global shortcut
// that works regardless of focus; registered only while an answer is
// showing, so it doesn't swallow Escape for other apps the rest of the time.
async function enableEscapeDismiss() {
    try {
        await invoke('enable_escape_dismiss');
    } catch (e) {
        console.warn('enable_escape_dismiss failed:', e);
    }
}

async function disableEscapeDismiss() {
    try {
        await invoke('disable_escape_dismiss');
    } catch (e) {
        console.warn('disable_escape_dismiss failed:', e);
    }
}

listen('dismiss-overlay', async () => {
    await dismissOverlay();
    resetSelection();
});

// Live answer streaming: the Rust command forwards each chunk from the
// backend's streaming endpoint here, tagged with the request_id it was
// called with. Only chunks matching the current request are applied — a
// superseded request's trailing chunks are dropped, same idea as the
// requestId guard on the final response.
listen('analyze-stream-chunk', (event) => {
    const { request_id, text } = event.payload;
    if (String(activeRequestId) !== request_id) return;

    loadingIndicator.classList.add('hidden');
    getOrCreateTooltip();
    document.getElementById('answer-text').textContent += text;
});

// Primary hotkey: fires immediately on hotkey press. Rust has already
// captured the screen, burned a marker in at the cursor position, and
// stashed it — this just opens a small input for the user's question. The
// actual backend call only fires once they submit (see runDirectAnalysis).
listen('show-overlay-direct', async () => {
    if (closeTimer) clearTimeout(closeTimer);
    mode = 'direct';
    activeRequestId++; // invalidate anything still in flight from before
    // A question asked while an explanation is playing pauses it instead of
    // ending it (see beginExplainInterrupt).
    const interrupting = liveExplainSession();
    if (interrupting) beginExplainInterrupt(); else stopExplainSession();

    img.style.display = 'none';
    selectionBox.style.display = 'none';
    selectionLabel.classList.add('hidden');
    toolbar.classList.add('hidden');
    currentRect = null;
    loadingIndicator.classList.add('hidden');
    const oldTooltip = document.getElementById('answer-tooltip');
    if (oldTooltip) oldTooltip.remove();
    const oldMarker = document.getElementById('pointer-marker');
    if (oldMarker && !interrupting) oldMarker.remove(); // the paused step's annotation stays

    const appWindow = Window.getCurrent();

    // Question step is interactive — unlike the click-through answer-display
    // phase, the user needs to actually type here, so the window must accept
    // keyboard/mouse input.
    await appWindow.setIgnoreCursorEvents(false);
    await appWindow.show();
    await appWindow.setFocus();

    // First run only: ask about telemetry before the query box appears, so
    // the very first event a user could generate is already governed by
    // their answer. Returns immediately on every later run.
    await askTelemetryConsentIfNeeded();

    // Nothing can run without an API key or a Pointr account: offer both
    // instead of a query box whose first answer would be an error.
    if (!(await askSetupChoiceIfNeeded())) return;

    directQueryInput.value = '';
    directQueryBox.classList.remove('hidden');
    updateCreditsMeter();
    btnHistory.classList.remove('hidden');
    directQueryInput.focus();
});

// ---------------------------------------------------------------------
// Push-to-talk (hold Ctrl+Win). Rust owns the hotkey, mic and on-device
// transcription (src-tauri/src/voice); this side only shows the listening
// state and, on release, sends the transcript down the exact same path as
// a typed question.
// ---------------------------------------------------------------------
const voicePill = document.getElementById('voice-pill');
const voiceText = document.getElementById('voice-text');
const voiceMeter = document.getElementById('voice-meter');

const voiceMode = document.getElementById('voice-mode');

/// Badge on the listening pill once "agent" / "explain" is recognised in
/// the live transcript (see voice-command.js), so a missed keyword is
/// visible before release rather than after.
function showVoiceMode(text) {
    const { mode } = parseVoiceCommand(text);
    voiceMode.classList.toggle('hidden', !mode);
    voiceMode.classList.toggle('explain', mode === 'explain' || mode === 'whiteboard');
    if (mode) voiceMode.textContent = { agent: 'Agent', explain: 'Explain', whiteboard: 'Whiteboard' }[mode];
}

/// Coarse buckets only; the transcript itself is never sent.
function voiceBucket(ms) {
    if (ms < 500) return '<0.5s';
    if (ms < 1000) return '0.5-1s';
    if (ms < 3000) return '1-3s';
    if (ms < 10000) return '3-10s';
    return '10s+';
}

async function showVoiceError(message) {
    // A failed attempt to ask something mid-walkthrough leaves it paused and
    // offers the resume, instead of ending it.
    const session = liveExplainSession();
    await showOverlayError(message, session ? () => offerExplainResume(session) : undefined);
}

listen('voice-listening', async () => {
    if (closeTimer) clearTimeout(closeTimer);
    mode = 'direct';
    activeRequestId++; // aborts anything in flight, same as the typed hotkey
    const interrupting = liveExplainSession();
    if (interrupting) beginExplainInterrupt(); else stopExplainSession();

    img.style.display = 'none';
    selectionBox.style.display = 'none';
    selectionLabel.classList.add('hidden');
    toolbar.classList.add('hidden');
    currentRect = null;
    loadingIndicator.classList.add('hidden');
    directQueryBox.classList.add('hidden');
    btnHistory.classList.add('hidden');
    errorToast.classList.add('hidden');
    for (const id of ['action-confirm-box', 'action-running-pill', 'multistep-confirm-box', 'multistep-progress-pill']) {
        document.getElementById(id).classList.add('hidden');
    }
    const oldTooltip = document.getElementById('answer-tooltip');
    if (oldTooltip) oldTooltip.remove();
    const oldMarker = document.getElementById('pointer-marker');
    if (oldMarker && !interrupting) oldMarker.remove(); // the paused step's annotation stays

    voiceText.textContent = 'Listening…';
    voiceMode.classList.add('hidden');
    voiceMeter.style.setProperty('--level', '0');
    voicePill.classList.remove('hidden');

    // Click-through and never focused: the user is holding Ctrl+Win over
    // whatever app they're in, and that app has to stay the foreground
    // window (an agent action types into it afterwards).
    const appWindow = Window.getCurrent();
    await appWindow.setIgnoreCursorEvents(true);
    await appWindow.show();
});

listen('voice-level', (event) => {
    // Speech RMS sits around 0.02-0.2; scale so normal talking fills the bars.
    const level = Math.min(1, (event.payload.level || 0) * 8);
    voiceMeter.style.setProperty('--level', level.toFixed(3));
});

listen('voice-partial', (event) => {
    if (event.payload.text) {
        voiceText.textContent = event.payload.text;
        showVoiceMode(event.payload.text);
    }
});

listen('voice-final', (event) => {
    const { text, engine, duration_ms, latency_ms } = event.payload;
    voicePill.classList.add('hidden');
    const outcome = text && text.trim() ? 'ok' : 'empty';
    captureTelemetry('voice_query_used', {
        engine,
        outcome,
        duration: voiceBucket(duration_ms),
        latency: voiceBucket(latency_ms),
    });
    if (outcome === 'empty') {
        showVoiceError("Didn't catch that. Hold Ctrl+Win, speak, then let go.");
        return;
    }
    runDirectAnalysis(voiceToQuery(text), 'voice');
});

listen('voice-cancelled', () => {
    voicePill.classList.add('hidden');
    const session = liveExplainSession();
    if (session) {
        offerExplainResume(session);
        return;
    }
    dismissOverlay();
});

listen('voice-error', (event) => {
    captureTelemetry('voice_query_used', { outcome: 'error' });
    showVoiceError(event.payload.message);
});

directQueryInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
        e.preventDefault();
        const text = directQueryInput.value.trim();
        directQueryBox.classList.add('hidden');
        btnHistory.classList.add('hidden');
        runDirectAnalysis(text);
    }
    // Escape falls through to the document-level keydown handler below —
    // the window is interactive at this point, so it's reliably delivered.
});

async function runDirectAnalysis(queryText, source = 'typed') {
    const agentMatch = queryText.trim().match(/^agent:\s*(.*)$/i);
    // "whiteboard: <topic>" is an explanation drawn on the whiteboard whatever
    // is on screen; the backend reads the prefix off the topic.
    const explainMatch = queryText.trim().match(/^(explain|whiteboard):\s*(.*)$/i);

    // A plain question asked while an explanation is playing is a follow-up to
    // it: no keyword needed, answered on its own, then the walkthrough can be
    // resumed. "agent:" / "explain:" start something new and end the old one.
    const followUp = !agentMatch && !explainMatch ? liveExplainSession() : null;

    // "make it shorter" right after Pointr typed a draft in this app: a request
    // to revise that draft, not a question about the screen. It runs as an
    // agent task that gets the draft verbatim and replaces it in place.
    const draft = !agentMatch && !explainMatch && !followUp && looksLikeDraftEdit(queryText)
        ? await freshDraft()
        : null;
    const runsAsAgent = !!agentMatch || !!draft;

    const requestId = ++activeRequestId;
    if (followUp) {
        followUp.pause();
        pauseExplainDrawing(followUp);
    } else {
        stopExplainSession();
    }
    const appWindow = Window.getCurrent();

    loadingLabel.textContent = runsAsAgent ? 'Queueing…' : (explainMatch ? 'Preparing…' : 'Thinking…');
    loadingIndicator.classList.remove('hidden');
    await appWindow.setIgnoreCursorEvents(true);
    await enableEscapeDismiss();

    // The resume prompt is up while the answer is still coming, not only after it.
    if (followUp) offerExplainResume(followUp);

    try {
        if (explainMatch) {
            // "explain" said or typed on its own carries no topic: walk through
            // whatever is on screen instead of explaining the word "explain:".
            const topic = explainMatch[2].trim() || 'what is on my screen right now';
            const onBoard = explainMatch[1].toLowerCase() === 'whiteboard';
            captureTelemetry('direct_query_sent', { mode: 'explain', source });

            // Steps arrive one by one as the model writes them (explain-step
            // events), so playback starts on the first instead of after the
            // whole walkthrough has been generated.
            const session = createExplainSession({ topic, requestId });
            session.streamId = String(requestId); // steps are matched to the request that asked for them
            explainSession = session;
            invoke('process_explain_stream', { topic: onBoard ? `whiteboard: ${topic}` : topic, requestId: String(requestId) })
                .then(() => session.finish())
                .catch((e) => session.finish(e));

            await session.firstStep();
            if (session.stopped) return; // dismissed or replaced while it was being prepared

            // A question asked before the first step arrived has taken over
            // the screen (and paused this); the walkthrough just waits behind it.
            const interrupted = requestId !== activeRequestId;

            if (session.steps.length === 0) {
                if (explainSession === session) explainSession = null;
                if (interrupted) return;
                trackQueryOutcome('explain', 'exception', source);
                loadingIndicator.classList.add('hidden');
                await showOverlayError(`${session.streamError || 'The explanation came back empty.'}`);
                return;
            }
            trackQueryOutcome('explain', 'ok', source);

            if (!interrupted) {
                loadingIndicator.classList.add('hidden');
                await appWindow.show();
                await appWindow.setAlwaysOnTop(true);
                await appWindow.setFocus();
            }

            await playExplainSession(session);
            return;
        }

        const agentTaskDescription = agentMatch
            ? (agentMatch[1] || "Analyze this for agent actions")
            : (draft ? queryText : null);
        // Fired here, when a question is actually sent — not on the hotkey
        // press, which only opens the overlay (it used to fire from Rust at
        // capture time, so it counted overlay opens, including cancelled
        // ones). agent: tasks report through their own agent_task_* events.
        if (!runsAsAgent) captureTelemetry('direct_query_sent', { mode: 'direct', source });
        const response = runsAsAgent
            ? await runAgentTask(agentTaskDescription, source, draft ? draft.text : '')
            : await invoke('process_direct', {
                query: queryText || null,
                requestId: String(requestId),
                extraContext: followUp ? explainContextText(followUp) : null,
            });
        if (!runsAsAgent) trackQueryOutcome('direct', response.answer_text, source);

        if (requestId !== activeRequestId) return; // superseded by a later press

        loadingIndicator.classList.add('hidden');
        // Re-assert show()/alwaysOnTop, not just setFocus(). alwaysOnTop is
        // set once at window creation — if any other topmost window (a
        // fullscreen video, a PiP player, DevTools) has since grabbed
        // topmost status, our window can end up genuinely behind it in
        // z-order even though Tauri still considers it "shown". Forcing it
        // here re-asserts frontmost at the exact moment we display the answer.
        await appWindow.show();
        await appWindow.setAlwaysOnTop(true);
        await appWindow.setFocus();

        if (response.multi_step_plan) {
            await runMultiStepLoop(agentTaskDescription, response.multi_step_plan, source);
            return;
        }

        await confirmProposedActionIfAny(response.proposed_action, draft);
        if (requestId !== activeRequestId) return; // could've been superseded during the confirm wait

        const rect = { x: 0, y: 0, width: window.innerWidth, height: window.innerHeight };
        renderResponse(response, rect, followUp);
    } catch (error) {
        if (requestId !== activeRequestId) return;
        if (!runsAsAgent) trackQueryOutcome(explainMatch ? 'explain' : 'direct', 'exception', source);

        console.error("Error in direct analysis:", error);
        await showOverlayError(`${error}`, followUp ? () => offerExplainResume(followUp) : undefined);
    }
}

// "explain: <topic>" walkthrough. The steps stream in while it plays: each is
// shown in a dedicated bottom caption bar (not the normal answer bubble) with
// its annotation, and the next one starts once this step's narration has
// actually finished speaking (real tts-ended event, or the fallback estimate,
// see startSpeakingIndicator) rather than after a fixed delay. If playback
// catches up with the model it simply waits for the next step to arrive.
// `requestId` guards against a dismiss/new request superseding the walkthrough
// (checked between every step, not just at the start).
let explainSession = null;

/// Ends the walkthrough in progress, if any (dismiss, or a request that
/// replaces it).
function stopExplainSession() {
    if (!explainSession) return;
    explainSession.stop();
    explainSession = null;
}

/// The walkthrough in progress, if it hasn't ended.
function liveExplainSession() {
    return explainSession && !explainSession.stopped && !explainSession.ended ? explainSession : null;
}

let explainHintTimer = null;

/// The small pill at the top of the overlay. null hides it.
function setExplainHint(text, autoHideMs = 0) {
    const hint = document.getElementById('storyboard-hint');
    clearTimeout(explainHintTimer);
    if (!text) {
        hint.classList.add('hidden');
        return;
    }
    hint.firstElementChild.textContent = text;
    hint.classList.remove('hidden');
    if (autoHideMs) explainHintTimer = setTimeout(() => hint.classList.add('hidden'), autoHideMs);
}

// Asking something while an explanation plays (hold the voice hotkey, or the
// typed one): the walkthrough pauses where it is, the question is answered on
// its own like any other, and then Space or Enter picks the explanation back
// up from the step that was interrupted. Esc ends everything.
let explainResumeSession = null;

function beginExplainInterrupt() {
    cancelExplainResumeKey();
    explainSession.pause(); // stops the narration, keeps the step
    pauseExplainDrawing(explainSession);
    stopSpeakingIndicator();
    invoke('stop_speech').catch(() => {}); // an earlier answer may still be speaking too
    setExplainHint('Paused');
}

function cancelExplainResumeKey() {
    if (!explainResumeSession) return;
    explainResumeSession = null;
    invoke('disable_resume_keys').catch(() => {});
}

/// Shows the resume prompt and arms Space / Enter. Called as soon as a
/// follow-up is sent, so it is on screen while the answer is still being
/// generated and streamed; pressing the key then drops the answer and carries
/// on. The keys are temporary global shortcuts (Rust enable_resume_keys), not
/// window focus: switching the transparent overlay to interactive and
/// focusing it while it was showing turned the whole overlay white.
async function offerExplainResume(session) {
    if (explainSession !== session || session.stopped) {
        // The walkthrough ended while this was being answered: nothing to
        // resume, so the answer closes like any other.
        if (closeTimer) clearTimeout(closeTimer);
        closeTimer = setTimeout(() => dismissOverlay(), 5000);
        return;
    }
    setExplainHint('Space or Enter to resume the explanation. Esc to stop');
    if (explainResumeSession === session) return; // already armed
    explainResumeSession = session;
    try {
        await invoke('enable_resume_keys');
    } catch (e) {
        // Another app owns Space or Enter globally. The DOM listener below
        // still works if the overlay happens to have focus.
        console.warn('enable_resume_keys failed:', e);
    }
}

listen('explain-resume-key', () => {
    if (explainResumeSession) resumeExplain(explainResumeSession);
});

document.addEventListener('keydown', (e) => {
    // The Enter that sends a follow-up arms the resume offer; that same
    // keypress must not then bubble up here and resume straight away.
    if (e.target === directQueryInput) return;
    if (explainResumeSession && (e.key === ' ' || e.key === 'Enter')) {
        e.preventDefault();
        resumeExplain(explainResumeSession);
    }
});

async function resumeExplain(session) {
    cancelExplainResumeKey();
    if (explainSession !== session || session.stopped) return;

    // The walkthrough owns the screen again: a follow-up answer still being
    // generated is dropped (new request id), and so is whatever it showed.
    session.requestId = ++activeRequestId;
    const tooltip = document.getElementById('answer-tooltip');
    if (tooltip) tooltip.remove();
    const marker = document.getElementById('pointer-marker');
    if (marker) marker.remove();
    loadingIndicator.classList.add('hidden');
    stopSpeakingIndicator();
    invoke('stop_speech').catch(() => {});

    setExplainHint('Esc to stop', 2500);
    session.resume();
}

/// What the model needs to know to answer a question asked mid-walkthrough.
function explainContextText(session) {
    const shown = session.steps.slice(0, session.index + 1);
    const current = session.steps[session.index];
    const lines = shown.map((step, i) => `${i + 1}. ${step.narration}`).join('\n');
    return [
        `The user is partway through a spoken, step-by-step walkthrough you gave them about "${session.topic}", over this same screen. The screenshot may show the walkthrough's own caption bar and annotations: those are Pointr's interface. If it shows a dark whiteboard with a hand-drawn diagram, that is the diagram you drew for this walkthrough, and the question may be about it.`,
        `Steps so far:\n${lines}`,
        current
            ? `They interrupted during step ${session.index + 1} ("${current.narration}") to ask the question below. Answer it directly and briefly in light of the walkthrough; do not repeat the walkthrough.`
            : '',
    ].filter(Boolean).join('\n').slice(0, 3800);
}

listen('explain-step', (event) => {
    const { request_id, step } = event.payload;
    const session = explainSession;
    if (!session || session.streamId !== request_id) return;
    session.push(step);
});

async function playExplainSession(session) {
    const bar = document.getElementById('storyboard-bar');
    const progress = document.getElementById('storyboard-progress');
    const caption = document.getElementById('storyboard-caption');

    // One dot per step, added as steps arrive (the total isn't known until the
    // model finishes).
    progress.innerHTML = '';
    const dotEls = [];
    const showStep = (step, idx) => {
        while (dotEls.length < session.steps.length) {
            const dot = document.createElement('div');
            dot.className = 'storyboard-progress-dot';
            progress.appendChild(dot);
            dotEls.push(dot);
        }
        dotEls.forEach((dot, i) => {
            dot.classList.toggle('active', i === idx);
            dot.classList.toggle('done', i < idx);
        });
        renderCaption(caption, step.narration);
        if (usesBoard(session.steps, idx)) {
            // Whiteboard: the board replaces any annotation on the screen,
            // and the caption stays at the bottom, under the board.
            bar.classList.remove('at-top');
            storyboardStage.clear();
            whiteboard.show(session.steps, idx, session.topic);
        } else {
            placeCaptionBar(bar, step);
            storyboardStage.show(session.steps, idx);
        }
    };

    bar.classList.remove('hidden', 'at-top');
    setExplainHint('Esc to stop', 4200);

    const outcome = await session.run({
        onStep: showStep,
        speak: (step) => speakStep(step.narration),
    });

    setExplainHint(null);
    bar.classList.add('hidden');
    if (explainSession === session) explainSession = null;
    if (outcome === 'finished' && session.requestId === activeRequestId) {
        // Every step's drawing stays up until the overlay closes.
        if (whiteboard.active) whiteboard.finish(session.steps);
        else storyboardStage.finish();
        if (closeTimer) clearTimeout(closeTimer);
        closeTimer = setTimeout(() => dismissOverlay(), 5000);
    } else {
        clearStoryboardShapes();
    }
}

/// The caption bar sits at the bottom centre unless that would cover what the
/// step is pointing at; then it moves to the top, if the top is clear.
function placeCaptionBar(bar, step) {
    const w = window.innerWidth, h = window.innerHeight;
    const target = focusRect(shapeGeometry(step, w, h));
    if (!target) return; // nothing to keep clear: stay where it is
    const barW = bar.offsetWidth || 400, barH = bar.offsetHeight || 80;
    const x = (w - barW) / 2;
    const bottomZone = { x, y: h - 76 - barH, w: barW, h: barH };
    const topZone = { x, y: 92, w: barW, h: barH };
    const toTop = rectsOverlap(target, bottomZone) && !rectsOverlap(target, topZone);
    if (toTop !== bar.classList.contains('at-top')) {
        bar.classList.toggle('at-top', toTop);
        // Replay the entrance so the move reads as intentional, not a jump.
        bar.style.animation = 'none';
        void bar.offsetHeight; // restart the CSS animation
        bar.style.animation = '';
    }
}

/// The step's narration, word by word: each word rises in a moment after the
/// one before, so the caption reads in roughly as it is spoken. The stagger
/// is capped so a long sentence is fully shown within about a second.
function renderCaption(caption, text) {
    caption.textContent = '';
    const words = text.split(/\s+/).filter(Boolean);
    const step = Math.min(45, 1100 / Math.max(1, words.length));
    words.forEach((word, i) => {
        const span = document.createElement('span');
        span.className = 'storyboard-word';
        span.style.animationDelay = `${Math.round(i * step)}ms`;
        span.textContent = word;
        caption.appendChild(span);
        if (i < words.length - 1) caption.appendChild(document.createTextNode(' '));
    });
}

// Every walkthrough shape, the spotlight, the numbered trail and the ghost
// cursor live in #storyboard-svg and are drawn by storyboard-stage.js.
const storyboardStage = createStoryboardStage(document.getElementById('storyboard-svg'));

// Whiteboard mode draws on its own board instead (whiteboard.js).
const whiteboard = createWhiteboard({
    panel: document.getElementById('whiteboard'),
    backdrop: document.getElementById('whiteboard-backdrop'),
    svg: document.getElementById('whiteboard-svg'),
    title: document.getElementById('whiteboard-title'),
});

function clearStoryboardShapes() {
    const oldMarker = document.getElementById('pointer-marker');
    if (oldMarker) oldMarker.remove();
    storyboardStage.clear();
    whiteboard.clear();
}

/// A question interrupted the walkthrough: the screen spotlight lifts so the
/// answer is readable, and the board, if there is one, is completed in place
/// (the question is likely about it).
function pauseExplainDrawing(session) {
    storyboardStage.pause();
    whiteboard.pause(session.steps, session.index);
}

// Speaks one walkthrough step. `done` resolves 'ended' once the narration has
// finished (or after a fixed pause if narration is off or fails), or
// 'cancelled' if cancel() was called first (pause / dismiss).
function speakStep(text) {
    let settle;
    const done = new Promise((resolve) => { settle = resolve; });
    let cancelled = false;
    let pauseTimer = null;

    const cancel = () => {
        if (cancelled) return;
        cancelled = true;
        clearTimeout(pauseTimer);
        stopSpeakingIndicator();
        invoke('stop_speech').catch(() => {});
        settle('cancelled');
    };
    const endAfterPause = () => {
        if (!cancelled) pauseTimer = setTimeout(() => settle('ended'), 1800);
    };

    invoke('get_speech_enabled')
        .then(async (enabled) => {
            if (cancelled) return;
            if (!enabled) {
                endAfterPause();
                return;
            }
            const header = document.querySelector('#storyboard-bar .answer-header');
            await startSpeakingIndicator(text, () => settle('ended'), header);
            // Cancelled while the listener was being attached: undo what that just set up.
            if (cancelled) {
                stopSpeakingIndicator();
                return;
            }
            invoke('speak_text', { text, voiceId: null }).catch(() => settle('ended'));
        })
        .catch(endAfterPause);

    return { done, cancel };
}

function resetSelection() {
    img.style.display = 'block';
    selectionBox.style.display = 'none';
    selectionLabel.classList.add('hidden');
    toolbar.classList.add('hidden');
    currentRect = null;
    queryInput.value = '';
    directQueryBox.classList.add('hidden');
    directQueryInput.value = '';
    btnHistory.classList.add('hidden');
}

// Bottom-right shortcut into the persisted run log (history.rs/history.js) —
// shown alongside the direct-query input, same lifecycle. Dismisses this
// overlay first (same cleanup Escape does) rather than leaving it open
// underneath the history window.
btnHistory.addEventListener('click', async () => {
    await dismissOverlay();
    resetSelection();
    try {
        const historyWindow = await Window.getByLabel('history');
        if (historyWindow) {
            await historyWindow.show();
            await historyWindow.setFocus();
        }
    } catch (e) {
        console.error('Failed to open history window:', e);
    }
});

container.addEventListener('mousedown', (e) => {
    // Region-select drag only applies in the secondary (manual crop) flow.
    if (mode !== 'region') return;
    // If clicking on toolbar, ignore
    if (e.target.closest('#toolbar')) return;

    isDrawing = true;
    startX = e.clientX;
    startY = e.clientY;

    selectionBox.style.left = startX + 'px';
    selectionBox.style.top = startY + 'px';
    selectionBox.style.width = '0px';
    selectionBox.style.height = '0px';
    selectionBox.style.display = 'block';
    toolbar.classList.add('hidden');
    selectionLabel.classList.remove('hidden');
});

container.addEventListener('mousemove', (e) => {
    if (!isDrawing) return;

    const currentX = e.clientX;
    const currentY = e.clientY;

    const width = Math.abs(currentX - startX);
    const height = Math.abs(currentY - startY);
    const left = Math.min(startX, currentX);
    const top = Math.min(startY, currentY);

    selectionBox.style.width = width + 'px';
    selectionBox.style.height = height + 'px';
    selectionBox.style.left = left + 'px';
    selectionBox.style.top = top + 'px';

    selectionLabel.textContent = `${Math.round(width)} × ${Math.round(height)}`;
    selectionLabel.style.left = left + 'px';
    selectionLabel.style.top = (top - 20) + 'px';
});

container.addEventListener('mouseup', (e) => {
    if (!isDrawing) return;
    isDrawing = false;

    // If the user just clicked without dragging, make a default 100x100 box
    if (selectionBox.offsetWidth <= 10 || selectionBox.offsetHeight <= 10) {
        const size = 100;
        selectionBox.style.width = size + 'px';
        selectionBox.style.height = size + 'px';
        selectionBox.style.left = (startX - size/2) + 'px';
        selectionBox.style.top = (startY - size/2) + 'px';
    }

    toolbar.classList.remove('hidden');
    selectionLabel.classList.add('hidden');

    // Position toolbar just below the selection box
    const boxRect = selectionBox.getBoundingClientRect();
    toolbar.style.bottom = 'auto';
    toolbar.style.right = 'auto';
    toolbar.style.left = boxRect.left + 'px';
    toolbar.style.top = (boxRect.bottom + 10) + 'px';

    currentRect = {
        x: parseInt(selectionBox.style.left),
        y: parseInt(selectionBox.style.top),
        width: selectionBox.offsetWidth,
        height: selectionBox.offsetHeight
    };

    queryInput.value = '';
    queryInput.focus();
});

queryInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !btnSubmit.disabled) {
        e.preventDefault();
        btnSubmit.click();
    }
});

btnCancel.addEventListener('click', async () => {
    const appWindow = Window.getCurrent();
    await appWindow.hide();
    resetSelection();
});

// Poll cap: originally 20 attempts * 1s = 20s, matching PRD §8's client-side
// timeout for a backend that never reaches a terminal state (worker down,
// stuck task). That was calibrated when every agent task was a single
// Gemini call — the filesystem/GitHub/multi-step phases each add real extra
// round trips (an MCP handshake, a second and sometimes third sequential
// Gemini call) that can genuinely take longer than 20s, especially GitHub's
// remote server over the network. User-reported: task succeeded (visible in
// the worker logs) but the UI had already shown a timeout error by then.
// 60s still catches a truly stuck/dead worker, just doesn't fire early on
// a slower-but-healthy multi-phase task.
// ---------------------------------------------------------------------
// Telemetry (opt-in, anonymous) — every call routes through Rust's
// capture_telemetry_event, which owns the enabled-check and the anonymous
// install id. Never pass query text, task descriptions, clipboard/file
// contents, answers, or tokens: categorical values and counts only.
// ---------------------------------------------------------------------
function captureTelemetry(name, properties) {
    // Fire-and-forget on this side too — a rejected promise here must not
    // surface in a user-facing flow.
    invoke('capture_telemetry_event', { name, properties: properties || {} })
        .catch((e) => console.debug('[telemetry] capture failed:', e));
}

/// Which capability a finished agent task actually exercised — enum-like,
/// derived from the response shape rather than from any of its content.
function capabilityUsed(response) {
    if (response.multi_step_plan) return 'multistep';
    if (response.proposed_action) return 'os_action';
    return 'none';
}

/// The backend swallows Gemini/tool failures into a plain string answer
/// instead of raising (GeminiService.*_sync, tasks.py's needs_* fallbacks),
/// so Celery reports the task as SUCCESS even when the "answer" is really
/// an error. Caught for real: two runs that had actually failed (a 503
/// from Gemini) showed up in telemetry as agent_task_completed, with no
/// agent_task_failed anywhere — the exact case this list exists to catch.
/// Matches ONLY these exact backend-authored fallback strings, never
/// free-text guessing against a real answer, which the model could
/// legitimately produce and must never get misclassified as a failure.
const BACKEND_ERROR_ANSWERS = [
    "Gemini API key not configured.",
    "OpenAI API key not configured.",
    "File access isn't set up yet — set POINTR_FS_ROOT_HOST in the project's .env to a real folder and restart the worker (docker compose up -d --build worker).",
    "Something went wrong reading files for this task.",
    "GitHub isn't connected yet — add a token in Settings.",
    "Something went wrong checking GitHub for this task.",
    "Web search isn't set up yet — add a Tavily API key in Settings.",
    "Something went wrong searching the web for this task.",
];
function isBackendErrorAnswer(answerText) {
    if (typeof answerText !== 'string') return false;
    return /^Error communicating with (Gemini|OpenAI):/.test(answerText) || BACKEND_ERROR_ANSWERS.includes(answerText);
}

/// Provider + model chosen in Settings, plus the OpenAI key only when OpenAI
/// is the provider — spread into every agent request body. On failure the
/// fields are simply left out and the backend uses Gemini defaults.
async function llmRequestFields() {
    try {
        return await invoke('get_llm_request_fields');
    } catch (e) {
        console.error('Failed to read model settings:', e);
        return {};
    }
}

/// Outcome of a plain question (not an agent: task, which reports its own
/// events). `mode` is one of 'direct' | 'region' | 'explain' — an enum, never
/// any text. Covers both ways a plain ask can fail: the backend swallowing a
/// Gemini error into the answer string (a 503 shows up as the answer itself,
/// streamed into the tooltip), and a thrown exception (network down, etc.).
/// The HTTP status inside "Error communicating with Gemini: 503 UNAVAILABLE..."
/// (or the same shape from OpenAI),
/// as a number (503, 429, 403...). Just the code, never the message text: it
/// separates "Google is overloaded" from "quota hit" from "bad API key" —
/// i.e. whether a failure is ours to fix — without sending anything free-form.
function upstreamStatus(answerText) {
    const m = typeof answerText === 'string'
        ? /^Error communicating with (?:Gemini|OpenAI): (\d{3})\b/.exec(answerText)
        : null;
    return m ? Number(m[1]) : null;
}

function trackQueryOutcome(mode, outcome, source = 'typed') {
    if (outcome === 'exception') {
        captureTelemetry('query_failed', { mode, source, reason: 'exception' });
    } else if (isBackendErrorAnswer(outcome)) {
        captureTelemetry('query_failed', { mode, source, reason: 'backend_error_answer', upstream_status: upstreamStatus(outcome) });
    } else {
        captureTelemetry('query_completed', { mode, source });
    }
}

/// Waits for one of a box's options: its key, or a click on a .setup-option
/// with that data-choice. The box stays up until then; Escape is taken over
/// from the global shortcut meanwhile, same as every other keypress gate.
async function pickOption(box, keys) {
    box.classList.remove('hidden');
    await disableEscapeDismiss();
    const choice = await new Promise((resolve) => {
        const finish = (value) => {
            document.removeEventListener('keydown', onKey);
            box.removeEventListener('click', onClick);
            resolve(value);
        };
        const onKey = (e) => {
            const value = keys[e.key.toLowerCase()];
            if (value) {
                e.preventDefault();
                finish(value);
            }
        };
        const onClick = (e) => {
            const option = e.target.closest('.setup-option');
            if (option) finish(option.dataset.choice);
        };
        document.addEventListener('keydown', onKey);
        box.addEventListener('click', onClick);
    });
    box.classList.add('hidden');
    await enableEscapeDismiss();
    return choice;
}

/// The two ways in: sign in with Google, or add an own key in Settings.
/// Always ends with the overlay closed.
async function showSetupChoice() {
    const appWindow = Window.getCurrent();
    await appWindow.setIgnoreCursorEvents(false);
    await appWindow.show();
    await appWindow.setFocus();
    const choice = await pickOption(document.getElementById('setup-choice-box'),
        { g: 'google', k: 'key', escape: 'later' });
    try {
        if (choice === 'google') await invoke('account_sign_in', { provider: 'google' });
        else if (choice === 'key') await invoke('open_settings', { tab: 'model' });
    } catch (e) {
        console.error('[setup] Failed to start setup:', e);
    }
    await dismissOverlay();
}

/// Shown while no own API key is stored and nobody is signed in, on a
/// backend that offers accounts (commands/account.rs account_setup_needed).
/// Resolves true when the query box should open as usual, false when the
/// choice was shown instead.
async function askSetupChoiceIfNeeded() {
    let needed = false;
    try {
        needed = await invoke('account_setup_needed');
    } catch (e) {
        console.error('[setup] Failed to check setup state:', e);
    }
    if (!needed) return true;
    await showSetupChoice();
    return false;
}

/// Out of today's credits: says when they come back and offers the own-key
/// route, which works right away. Always ends with the overlay closed.
async function showOutOfCredits(resetsAt) {
    const appWindow = Window.getCurrent();
    // With a key already saved (paying with credits by choice), K switches
    // back to it; otherwise K opens Settings to add one.
    const pay = await invoke('get_pay_with').catch(() => null);
    const canSwitch = Boolean(pay && pay.has_key);
    document.getElementById('credits-out-switch').classList.toggle('hidden', !canSwitch);
    document.getElementById('credits-out-add').classList.toggle('hidden', canSwitch);
    document.getElementById('credits-out-when').textContent = canSwitch
        ? `They come back${resetPhrase(resetsAt)}. Your own API key can take over until then.`
        : `They come back${resetPhrase(resetsAt)}. Add your own API key to keep going now.`;
    await appWindow.setIgnoreCursorEvents(false);
    await appWindow.show();
    await appWindow.setFocus();
    const choice = await pickOption(document.getElementById('credits-out-box'),
        { k: canSwitch ? 'switch' : 'key', escape: 'close' });
    try {
        if (choice === 'switch') await invoke('set_pay_with', { payWith: 'key' });
        else if (choice === 'key') await invoke('open_settings', { tab: 'model' });
    } catch (e) {
        console.error('[credits] Failed to act on choice:', e);
    }
    await dismissOverlay();
}

/// " at 05:30", or " tomorrow" when the time is unknown.
function resetPhrase(iso) {
    const at = iso ? new Date(iso) : null;
    return at && !isNaN(at) ? ` at ${at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}` : ' tomorrow';
}

/// Today's credits after the query box's hint, when requests run on a
/// Pointr account; hidden otherwise. Amber from 80% used, red at none left.
/// Filled in after the box opens, so a slow backend never delays it.
async function updateCreditsMeter() {
    const meter = document.getElementById('credits-meter');
    const credits = await invoke('account_meter').catch(() => null);
    if (!credits) {
        meter.classList.add('hidden');
        return;
    }
    const { remaining, allowance, resets_at: resetsAt } = credits;
    meter.textContent = remaining > 0
        ? `${remaining} of ${allowance} credits left today`
        : `Out of credits until${resetPhrase(resetsAt).replace(' at', '')}`;
    meter.classList.toggle('out', remaining <= 0);
    meter.classList.toggle('low', remaining > 0 && remaining <= allowance * 0.2);
    meter.classList.remove('hidden');
}

/// One-time opt-in prompt, shown before the first query box ever appears.
/// Enter enables, Escape skips; either answer is remembered so this never
/// asks twice. Fails closed and silently: if the setting can't be read or
/// written, telemetry simply stays off.
async function askTelemetryConsentIfNeeded() {
    let alreadyAsked = true;
    try {
        alreadyAsked = await invoke('get_telemetry_prompt_shown');
    } catch (e) {
        console.error('[telemetry] Failed to read prompt state:', e);
        return; // fail closed — don't prompt, don't enable
    }
    if (alreadyAsked) return;

    const box = document.getElementById('telemetry-consent-box');
    box.classList.remove('hidden');
    // Same Escape-race handling as every other keypress gate in this file:
    // disable the global Escape shortcut so only this listener can resolve.
    await disableEscapeDismiss();

    const enabled = await new Promise((resolve) => {
        const onKey = (e) => {
            if (e.key === 'Enter' || e.key === 'Escape') {
                e.preventDefault();
                document.removeEventListener('keydown', onKey);
                resolve(e.key === 'Enter');
            }
        };
        document.addEventListener('keydown', onKey);
    });

    box.classList.add('hidden');
    await enableEscapeDismiss();

    try {
        await invoke('set_telemetry_enabled', { enabled });
        await invoke('set_telemetry_prompt_shown', { shown: true });
    } catch (e) {
        console.error('[telemetry] Failed to persist consent choice:', e);
    }
}

const AGENT_POLL_MAX_ATTEMPTS = 60;
const AGENT_POLL_INTERVAL_MS = 1000;

/// Ids that tie agent work to the same conversation as the questions asked
/// before it (backend session_memory.py): thread_id follows the user across
/// apps for a few minutes, session_id is the foreground app's. Falls back to a
/// throwaway session, as agent tasks always used to have, if nothing has been
/// captured yet.
async function getConversationIds() {
    try {
        const ids = await invoke('get_conversation_ids');
        if (ids && ids.session_id) return { sessionId: ids.session_id, threadId: ids.thread_id || '' };
    } catch (e) {
        console.error('Failed to read conversation ids:', e);
    }
    return { sessionId: crypto.randomUUID(), threadId: '' };
}

// The last text Pointr typed for the user (a drafted reply and the like), kept
// so a following "make it shorter" can revise it. Memory-only, like everything
// else here, and only trusted for DRAFT_REVISE_WINDOW_MS inside the same app.
const DRAFT_REVISE_WINDOW_MS = 10 * 60 * 1000;
const MIN_DRAFT_CHARS = 15;
let lastDraft = null;

async function rememberDraft(text) {
    if (typeof text !== 'string' || text.length < MIN_DRAFT_CHARS) return;
    const { sessionId } = await getConversationIds();
    lastDraft = { text, sessionId, at: Date.now() };
}

/// The draft typed recently in the app the user is in now, or null.
async function freshDraft() {
    if (!lastDraft || Date.now() - lastDraft.at > DRAFT_REVISE_WINDOW_MS) return null;
    const { sessionId } = await getConversationIds();
    return sessionId === lastDraft.sessionId ? lastDraft : null;
}

// `previousDraft`: the text being revised (see freshDraft), sent verbatim.
async function runAgentTask(taskDescription, source = 'typed', previousDraft = '') {
    const { sessionId, threadId } = await getConversationIds();

    let clipboardText = "";
    try {
        clipboardText = await invoke('read_clipboard');
        console.log(`[agent] clipboard read: ${clipboardText.length} chars, preview="${clipboardText.slice(0, 40)}"`);
    } catch (e) {
        console.error("[agent] Failed to read clipboard:", e);
    }

    // Without this, agent tasks were text-only and had nothing to look at —
    // "reply to the message on screen" fell back to clipboard content as the
    // only available context, since it was the only thing there was.
    // Usually a ref to the copy uploaded in the background at capture time
    // (commands/stage.rs), otherwise the screenshot inline.
    let screenshotFields = { screenshot_base64: "", screenshot_ref: "" };
    try {
        screenshotFields = await invoke('get_screenshot_for_request');
    } catch (e) {
        console.error("[agent] Failed to read current screenshot:", e);
    }

    // Decrypted (DPAPI) fresh per request, same as clipboard/screenshot —
    // never persisted anywhere beyond this one request; empty string if
    // GitHub isn't connected in Settings, not an error.
    let githubToken = "";
    try {
        githubToken = await invoke('get_github_token_for_request');
    } catch (e) {
        console.error("[agent] Failed to read GitHub token:", e);
    }

    // BYOK — same decrypt-fresh-per-request pattern as the GitHub token.
    // Empty if the user hasn't added a key in Settings yet; the backend
    // falls back to its own .env key (if any) rather than erroring.
    let geminiApiKey = "";
    try {
        geminiApiKey = await invoke('get_gemini_key_for_request');
    } catch (e) {
        console.error("[agent] Failed to read Gemini key:", e);
    }
    let tavilyApiKey = "";
    try {
        tavilyApiKey = await invoke('get_tavily_key_for_request');
    } catch (e) {
        console.error("[agent] Failed to read Tavily key:", e);
    }
    const llmFields = await llmRequestFields();

    // Categorical only — never the task text itself. See telemetry.rs.
    captureTelemetry('agent_task_started', { source });

    const postTask = (fields) => fetch(`${API_BASE_URL}/api/agent/task`, {
        method: "POST",
        headers: API_HEADERS,
        body: JSON.stringify({
            task_description: taskDescription,
            session_id: sessionId,
            thread_id: threadId,
            previous_draft: previousDraft,
            clipboard_text: clipboardText,
            ...fields,
            github_token: githubToken,
            gemini_api_key: geminiApiKey,
            tavily_api_key: tavilyApiKey,
            ...llmFields,
        })
    });
    let postRes = await postTask(screenshotFields);
    if (postRes.status === 409 && screenshotFields.screenshot_ref) {
        // The server no longer has the staged copy: resend inline, once.
        const inline = await invoke('get_current_screenshot_base64').catch(() => "");
        postRes = await postTask({ screenshot_base64: inline, screenshot_ref: "" });
    }
    const { task_id } = await postRes.json();

    for (let attempt = 0; attempt < AGENT_POLL_MAX_ATTEMPTS; attempt++) {
        await new Promise(r => setTimeout(r, AGENT_POLL_INTERVAL_MS));

        const getRes = await fetch(`${API_BASE_URL}/api/agent/task/${task_id}`, {
            headers: { "X-Pointr-Client-Key": CLIENT_KEY }
        });
        const statusData = await getRes.json();

        if (statusData.status === "SUCCESS") {
            const clipboardWrite = statusData.result.clipboard_write;
            if (typeof clipboardWrite === 'string') {
                try {
                    await invoke('write_clipboard', { text: clipboardWrite });
                } catch (e) {
                    console.error("Failed to write clipboard:", e);
                }
            }
            const result = {
                answer_text: statusData.result.result,
                pointer_target: statusData.result.pointer_target,
                proposed_action: statusData.result.proposed_action || null,
                multi_step_plan: statusData.result.multi_step_plan || null
            };
            if (isBackendErrorAnswer(result.answer_text)) {
                captureTelemetry('agent_task_failed', { source, reason: 'backend_error_answer', upstream_status: upstreamStatus(result.answer_text) });
            } else {
                captureTelemetry('agent_task_completed', { source, capability: capabilityUsed(result) });
            }
            return result;
        } else if (statusData.status === "FAILURE") {
            captureTelemetry('agent_task_failed', { source, reason: 'backend_failure' });
            throw new Error("Task failed: " + statusData.result);
        }
    }

    captureTelemetry('agent_task_failed', { source, reason: 'timeout' });
    throw new Error(`Agent task timed out after ${AGENT_POLL_MAX_ATTEMPTS * AGENT_POLL_INTERVAL_MS / 1000}s`);
}

/// Settings' "On-screen actions": 'off' | 'ask' | 'allow'. Fails closed to
/// 'off' if it can't be read, so a broken settings file never lets actions
/// run unprompted.
async function getActionPermission() {
    try {
        return await invoke('get_action_permission');
    } catch (e) {
        console.error('Failed to read action permission:', e);
        return 'off';
    }
}

/// Enter/Esc wait on the overlay, used by both confirm prompts. Disables
/// the global Escape-dismiss shortcut for its duration: left alone, an Esc
/// here could trigger dismissOverlay() without resolving this promise,
/// orphaning the listener, and a later unrelated Enter would then resolve
/// it as a confirm and run the stale action for real.
async function waitForEnterOrEscape() {
    await disableEscapeDismiss();
    return new Promise((resolve) => {
        const onKey = (e) => {
            if (e.key === 'Enter' || e.key === 'Escape') {
                e.preventDefault();
                document.removeEventListener('keydown', onKey);
                resolve(e.key === 'Enter');
            }
        };
        document.addEventListener('keydown', onKey);
    });
}

// Gate before any agent-proposed desktop action (type_text/open_app)
// actually runs — shows the model's plain-language description and waits
// for a real keypress. Window goes interactive for this (Enter/Esc via a
// plain DOM listener), same as direct-query-box, since every other overlay
// state is click-through and a clickable Confirm/Cancel button would have
// the exact same "can never be clicked" problem already hit elsewhere.
// No-op if there's no proposed action (the common case).
// `revising`: the draft being revised (see freshDraft), when this action is
// the revised text. It then replaces the old draft in place (select all, then
// type) instead of being typed after it.
async function confirmProposedActionIfAny(action, revising = null) {
    if (!action) return;

    // 'off': skip silently, answer_text still shows normally.
    const permission = await getActionPermission();
    if (permission === 'off') return;

    const appWindow = Window.getCurrent();
    const box = document.getElementById('action-confirm-box');
    const typeSection = document.getElementById('action-confirm-type');
    const openSection = document.getElementById('action-confirm-open');
    const runningPill = document.getElementById('action-running-pill');

    if (action.action_type !== 'type_text' && action.action_type !== 'open_app') {
        return; // unrecognized action type — nothing sensible to run
    }

    let target = '';
    if (action.action_type === 'type_text') {
        try {
            target = await invoke('get_active_window_title');
        } catch (e) {
            console.error('Failed to read active window title:', e);
        }
    }

    // 'allow' skips the prompt entirely; the running pill below still says
    // what's happening, and Esc still dismisses.
    const replacing = !!revising && action.action_type === 'type_text';

    if (permission === 'ask') {
        if (action.action_type === 'type_text') {
            document.getElementById('action-confirm-type-title').textContent = replacing
                ? (target ? `Replace your draft in ${target}` : 'Replace your draft in the focused field')
                : (target ? `Type into ${target}` : 'Type into the focused field');
            typeSection.classList.remove('hidden');
            openSection.classList.add('hidden');
        } else {
            document.getElementById('action-confirm-open-title').textContent = `Open ${action.app_name}`;
            openSection.classList.remove('hidden');
            typeSection.classList.add('hidden');
        }

        await appWindow.setIgnoreCursorEvents(false);
        await appWindow.setFocus();
        box.classList.remove('hidden');

        const confirmed = await waitForEnterOrEscape();

        if (!confirmed) {
            // Esc here cancels the action AND closes the whole overlay — same
            // meaning Esc has everywhere else in the app, rather than skipping
            // just the action and falling through to show the answer anyway.
            // dismissOverlay() handles hiding action-confirm-box, restoring
            // click-through, and disabling the escape shortcut itself, so there's
            // nothing left to re-enable/restore here.
            await dismissOverlay();
            return;
        }

        await enableEscapeDismiss();

        box.classList.add('hidden');
        // Restore click-through — every other answer-display state runs this
        // way, so the normal renderResponse() flow that follows stays consistent.
        await appWindow.setIgnoreCursorEvents(true);
    }

    document.getElementById('action-running-text').textContent =
        action.action_type === 'type_text'
            ? (replacing ? `Rewriting your draft in ${target || 'the focused field'}…` : `Typing into ${target || 'the focused field'}…`)
            : `Opening ${action.app_name}…`;
    runningPill.classList.remove('hidden');

    try {
        if (action.action_type === 'type_text') {
            await invoke('execute_type_text', { text: action.text, replaceExisting: replacing });
            // So the next "make it shorter" revises this one.
            await rememberDraft(action.text);
        } else if (action.action_type === 'open_app') {
            await invoke('execute_open_app', { appName: action.app_name });
        }
    } catch (e) {
        console.error('Action execution failed:', e);
        // The window is already click-through here (set above, before
        // execute_type_text/execute_open_app ran) — the close button would
        // be dead, so hide it same as showOverlayError does.
        errorClose.classList.add('hidden');
        showError(`Action failed: ${e}`, () => errorClose.classList.remove('hidden'));
    } finally {
        runningPill.classList.add('hidden');
    }
}

const MULTI_STEP_MAX_STEPS = 12;
const MULTI_STEP_STEP_DELAY_MS = 900; // let the UI settle after an action before the next screenshot

// Per-run step trace — no UI for this yet, but every decision the model makes
// during a multi-step run (what it saw, what it chose, whether execution
// actually succeeded) gets recorded here so a future panel (or devtools, for
// now: window.pointrAgentTraces) can show/debug a run after the fact.
// Screenshots make each run non-trivial in memory, so only the most recent
// AGENT_TRACE_MAX_RUNS are kept.
const AGENT_TRACE_MAX_RUNS = 5;
const agentTraceLog = [];
window.pointrAgentTraces = agentTraceLog;
window.pointrLastAgentTrace = () => agentTraceLog[agentTraceLog.length - 1] || null;
// Persisted (image-free) history, most recent first — for console testing
// until a real history panel exists: window.pointrGetAgentHistory().then(console.table)
window.pointrGetAgentHistory = () => invoke('get_agent_history');
window.pointrClearAgentHistory = () => invoke('clear_agent_history');

function startAgentTrace(taskDescription, plan) {
    const trace = {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        taskDescription,
        plan: [...plan],
        startedAt: new Date().toISOString(),
        finishedAt: null,
        finalAnswer: null,
        stopReason: null, // 'done' | 'max_steps' | 'aborted' | 'screenshot_error' | 'network_error'
        steps: [],
    };
    agentTraceLog.push(trace);
    if (agentTraceLog.length > AGENT_TRACE_MAX_RUNS) agentTraceLog.shift();
    return trace;
}

// Strips screenshots and normalizes to camelCase for the Rust side — the
// in-memory trace above keeps screenshot_base64 for live devtools debugging,
// but persisted history doesn't need the pixels, only what was decided and
// whether it actually ran. Keeping images out of agent_history.json is what
// keeps that file small enough to just always persist every run.
function traceToHistoryRecord(trace) {
    return {
        id: trace.id,
        taskDescription: trace.taskDescription,
        plan: trace.plan,
        startedAt: trace.startedAt,
        finishedAt: trace.finishedAt,
        finalAnswer: trace.finalAnswer,
        stopReason: trace.stopReason,
        steps: trace.steps.map((s) => ({
            index: s.index,
            decidedAt: s.decidedAt,
            actionType: s.action_type,
            description: s.description ?? null,
            point: s.point ?? null,
            text: s.text ?? null,
            appName: s.app_name ?? null,
            key: s.key ?? null,
            button: s.button ?? null,
            double: s.double ?? null,
            direction: s.direction ?? null,
            amount: s.amount ?? null,
            waitMs: s.wait_ms ?? null,
            url: s.url ?? null,
            ref: s.ref ?? null,
            browserSnapshotError: s.browserSnapshotError ?? null,
            answerText: s.answer_text ?? null,
            executed: s.executed,
            executionError: s.executionError ?? null,
        })),
    };
}

function finishAgentTrace(trace, stopReason, finalAnswer, source = 'typed') {
    trace.finishedAt = new Date().toISOString();
    trace.stopReason = stopReason;
    trace.finalAnswer = finalAnswer;
    console.log(`[agent-trace] run finished (${stopReason}, ${trace.steps.length} steps):`, trace);
    invoke('save_agent_trace', { record: traceToHistoryRecord(trace) }).catch((e) => {
        console.error('[agent-trace] failed to persist history:', e);
    });
    // Counts and an enum only — no step descriptions, text, or targets.
    const failedSteps = trace.steps.filter((s) => s.executed === false || s.executionError).length;
    captureTelemetry('multistep_run_completed', {
        source,
        step_count: trace.steps.length,
        aborted: stopReason === 'aborted',
        ended_reason: stopReason === 'done' && failedSteps > 0 ? 'done_with_errors' : stopReason,
        browser_used: trace.steps.some((s) => String(s.action_type || '').startsWith('browser_')),
    });

    // No-op in release builds (Rust side checks debug_assertions).
    invoke('save_run_debug_screenshots', {
        screenshots: trace.steps.map((s) => s.screenshot_base64 || null),
    }).catch((e) => {
        console.error('[agent-trace] failed to save debug screenshots:', e);
    });
}

// Gate before a multi-step automation sequence runs — shows the model's
// rough plan once (not per-step, tedious past 2-3 steps) and waits for a
// real keypress, same confirm pattern as confirmProposedActionIfAny. Once
// confirmed, steps run automatically: fresh screenshot -> ask the backend
// for just the next action -> execute it -> repeat, re-grounding off the
// real screen each time rather than trusting the upfront plan's guesses.
// No-op if there's no plan (the common case).
async function runMultiStepLoop(taskDescription, plan, source = 'typed') {
    if (!plan || !plan.length) return;

    // A browser session (commands/browser.rs) is deliberately left open
    // after a PAST run ends cleanly, so the user can actually see/use its
    // result — but that means a fresh run has no local memory of it. Clear
    // any such leftover here so a new task never silently inherits a
    // stale, already-navigated browser from an unrelated earlier one.
    // Best-effort: no session to close is the common case, not an error.
    try {
        await invoke('close_browser_session');
    } catch (e) {
        console.error('Failed to clear a leftover browser session:', e);
    }

    // 'off': skip silently, answer_text still shows normally.
    const permission = await getActionPermission();
    if (permission === 'off') return;

    // The finished run is remembered under these, so the next question or task
    // can refer back to what just happened.
    const { sessionId, threadId } = await getConversationIds();

    const appWindow = Window.getCurrent();
    const box = document.getElementById('multistep-confirm-box');
    const title = document.getElementById('multistep-confirm-title');
    const planList = document.getElementById('multistep-confirm-plan');
    const progressPill = document.getElementById('multistep-progress-pill');
    const progressText = document.getElementById('multistep-progress-text');

    // 'allow' starts immediately: the progress pill shows each step as it
    // runs and Esc aborts at any point, same as after a confirmed plan.
    if (permission === 'ask') {
        title.textContent = `I'll do this in ${plan.length} steps:`;
        planList.innerHTML = '';
        plan.forEach((step) => {
            const li = document.createElement('li');
            li.textContent = step;
            planList.appendChild(li);
        });

        await appWindow.setIgnoreCursorEvents(false);
        await appWindow.setFocus();
        box.classList.remove('hidden');

        const confirmed = await waitForEnterOrEscape();

        box.classList.add('hidden');

        if (!confirmed) {
            await dismissOverlay();
            return;
        }
    }

    // Running phase: window goes click-through like every other answer
    // state, and Escape routes through the global shortcut again (a
    // click-through window can't reliably keep DOM keyboard focus — the
    // same reason that shortcut exists at all). dismissOverlay() bumps
    // activeRequestId, which this loop checks between every step to abort.
    await appWindow.setIgnoreCursorEvents(true);
    await enableEscapeDismiss();
    const requestId = activeRequestId;
    const trace = startAgentTrace(taskDescription, plan);

    progressPill.classList.remove('hidden');
    const completedSteps = [];
    let finalAnswer = null;
    let stopReason = null;

    let geminiApiKey = "";
    try {
        geminiApiKey = await invoke('get_gemini_key_for_request');
    } catch (e) {
        console.error('[multistep] Failed to read Gemini key:', e);
    }
    const llmFields = await llmRequestFields();

    // Detects the SAME action proposed back to back, by actual parameters —
    // not by the model's own free-text description, which gets reworded
    // every time even when the underlying action is identical (confirmed
    // for real: 8 consecutive retypes of the same text, each phrased
    // differently — "Type the identified IP address...", "Typing the
    // identified IPv4 address...", none recognized by the model itself as
    // a repeat of the last one). On detection, one corrective re-ask is
    // attempted (see stuck_on_repeat below) before giving up.
    //
    // click gets its own comparison: Gemini's point estimate jitters a few
    // units between repeated attempts at the same visual target instead of
    // landing on the exact same [y, x] twice — confirmed for real, a run
    // that clicked a LinkedIn shortcut 3 times at [226,792]/[227,792]/
    // [226,792], never byte-identical, so exact-match comparison never
    // caught it as a repeat and the corrective re-ask never fired. Distance
    // within CLICK_REPEAT_DISTANCE (normalized 0-1000, same space as point)
    // counts as "the same attempt" for every other action type; anything
    // else still needs an exact match.
    const CLICK_REPEAT_DISTANCE = 40;
    let lastAction = null;
    const actionSignature = (s) => JSON.stringify({
        t: s.action_type, text: s.text || null, point: s.point || null,
        app: s.app_name || null, key: s.key || null, button: s.button || null,
        double: s.double || null, direction: s.direction || null, amount: s.amount || null,
    });
    const sameAction = (a, b) => {
        if (!a || !b || a.action_type !== b.action_type) return false;
        if (a.action_type === 'click') {
            if ((a.button || 'left') !== (b.button || 'left')) return false;
            if (!!a.double !== !!b.double) return false;
            if (!Array.isArray(a.point) || !Array.isArray(b.point)) return false;
            const dy = a.point[0] - b.point[0];
            const dx = a.point[1] - b.point[1];
            return Math.sqrt(dy * dy + dx * dx) <= CLICK_REPEAT_DISTANCE;
        }
        return actionSignature(a) === actionSignature(b);
    };
    // browser_open/browser_close are idempotent in Rust (start_browser_
    // session is a no-op if a session's already open) — repeating either
    // costs nothing, so they shouldn't count toward "stuck". Confirmed for
    // real: the model proposed browser_open twice in a row (plan text
    // still said "Open the Brave browser", a holdover from before this
    // action existed) and the ONLY actual problem was the repeat-guard
    // killing an otherwise-harmless run over it.
    const EXEMPT_FROM_REPEAT_CHECK = new Set(['done', 'error', 'browser_open', 'browser_close']);

    // Local Playwright browser session (commands/browser.rs) — spawned on
    // the user's own machine so browser steps click by accessibility ref
    // instead of guessed pixel coordinates. Tracked here so (a) the loop
    // knows whether to fetch a browser_snapshot before each decision, and
    // (b) the process actually gets torn down on every exit path, not just
    // the happy one — a Chromium instance left running after an aborted or
    // errored task would otherwise linger silently.
    let browserSessionActive = false;
    async function closeBrowserIfOpen() {
        if (!browserSessionActive) return;
        browserSessionActive = false;
        try {
            await invoke('close_browser_session');
        } catch (e) {
            console.error('Failed to close browser session:', e);
        }
    }

    for (let i = 0; i < MULTI_STEP_MAX_STEPS; i++) {
        if (requestId !== activeRequestId) { await closeBrowserIfOpen(); finishAgentTrace(trace, 'aborted', null, source); return; } // aborted

        progressText.textContent = `Step ${i + 1}: deciding…`;

        let screenshotBase64;
        try {
            screenshotBase64 = await invoke('capture_fresh_screenshot');
        } catch (e) {
            console.error('Failed to capture screenshot for step:', e);
            finalAnswer = 'Lost track of the screen mid-task — stopping here.';
            stopReason = 'screenshot_error';
            break;
        }

        // Supplements the pixel screenshot when a browser_open has already
        // run this task — the backend folds it into the prompt as a
        // ref-tagged element list, which is what lets browser_click/
        // browser_type target exactly instead of guessing a coordinate.
        // A failure here just means one step falls back to pixel clicking,
        // not worth aborting the whole run over.
        let browserSnapshot = null;
        let browserSnapshotError = null;
        if (browserSessionActive) {
            try {
                browserSnapshot = await invoke('browser_snapshot');
            } catch (e) {
                // Recorded onto the step below, not just console.error'd —
                // this failing silently is exactly how a totally broken
                // snapshot (a removed Playwright API) went unnoticed for
                // the whole life of the feature: every browser run quietly
                // degraded to pixel-guessing and the trace showed nothing
                // wrong. A silent fallback that hides a dead feature is
                // worse than a loud one.
                browserSnapshotError = String(e);
                console.error('Failed to capture browser snapshot:', e);
            }
        }

        let step;
        try {
            const res = await fetch(`${API_BASE_URL}/api/agent/step`, {
                method: "POST",
                headers: await authedHeaders(),
                body: JSON.stringify({
                    task_description: taskDescription,
                    session_id: sessionId,
                    thread_id: threadId,
                    plan,
                    completed_steps: completedSteps,
                    screenshot_base64: screenshotBase64,
                    gemini_api_key: geminiApiKey,
                    ...llmFields,
                    browser_snapshot: browserSnapshot,
                })
            });
            if (!res.ok) {
                finalAnswer = friendlyError(await res.text());
                stopReason = 'backend_error';
                break;
            }
            step = await res.json();
        } catch (e) {
            console.error('Step decision request failed:', e);
            finalAnswer = 'Lost connection while figuring out the next step — stopping here.';
            stopReason = 'network_error';
            break;
        }

        if (requestId !== activeRequestId) { await closeBrowserIfOpen(); finishAgentTrace(trace, 'aborted', null, source); return; } // aborted while awaiting

        console.log(`[multistep] step ${i + 1}:`, JSON.stringify(step));

        // Repeat detection + ONE active corrective re-ask, before checking
        // action_type at all — a correction can itself resolve to done/error,
        // so those checks run after this, against whatever `step` ends up
        // being (original or corrected). This replaced a passive "count to
        // 3 identical repeats then give up" — that let the model burn 2
        // guaranteed-failing repeats before stopping, on the assumption it
        // might self-correct on its own from the prompt's general "don't
        // repeat" instruction. It doesn't, reliably (confirmed for real,
        // repeatedly). Now it gets exactly one forceful, targeted nudge at
        // the moment it's detected stuck, then stops if that doesn't help.
        if (!EXEMPT_FROM_REPEAT_CHECK.has(step.action_type) && sameAction(step, lastAction)) {
            progressText.textContent = 'Correcting course…';
            let corrected = null;
            try {
                const res2 = await fetch(`${API_BASE_URL}/api/agent/step`, {
                    method: "POST",
                    headers: await authedHeaders(),
                    body: JSON.stringify({
                        task_description: taskDescription,
                        session_id: sessionId,
                        thread_id: threadId,
                        plan,
                        completed_steps: completedSteps,
                        screenshot_base64: screenshotBase64,
                        gemini_api_key: geminiApiKey,
                        ...llmFields,
                        browser_snapshot: browserSnapshot,
                        stuck_on_repeat: true,
                    })
                });
                corrected = await res2.json();
            } catch (e) {
                console.error('Corrective re-ask failed:', e);
            }

            if (requestId !== activeRequestId) { await closeBrowserIfOpen(); finishAgentTrace(trace, 'aborted', null, source); return; }

            if (corrected && corrected.action_type) {
                if (corrected.action_type === 'done' || corrected.action_type === 'error' || !sameAction(corrected, step)) {
                    console.log(`[multistep] step ${i + 1} corrected:`, JSON.stringify(corrected));
                    step = corrected;
                }
                // else: proposed the exact same thing even after an explicit
                // warning — genuinely stuck, falls through to the check below.
            }
        }

        // Backend-synthesized only (agent.py's /step route) — a Gemini call
        // failure or malformed response, never a real model decision. Was
        // previously indistinguishable from "done" (same action_type),
        // which showed a failed step as a green "Completed" run for real.
        if (step.action_type === 'error') {
            finalAnswer = step.answer_text || 'Something went wrong deciding the next step.';
            stopReason = 'network_error';
            trace.steps.push({
                index: i + 1,
                decidedAt: new Date().toISOString(),
                action_type: 'error',
                description: step.description || null,
                answer_text: step.answer_text || null,
                screenshot_base64: screenshotBase64,
                executed: false,
                executionError: step.answer_text || null,
            });
            break;
        }

        if (step.action_type === 'done') {
            // The model occasionally emits a stray JSON-shaped string here
            // instead of a real sentence (seen for real: answer_text that
            // was itself another action's JSON, echoed back malformed) —
            // showing that verbatim looks broken. Raw value still goes into
            // the trace for debugging; only the user-facing text is cleaned.
            const rawAnswer = typeof step.answer_text === 'string' ? step.answer_text.trim() : '';
            const looksLikeStrayJson = rawAnswer.startsWith('{') && rawAnswer.endsWith('}');
            finalAnswer = (rawAnswer && !looksLikeStrayJson)
                ? rawAnswer
                : "Done, but the model's summary came back malformed — check the result directly.";
            stopReason = 'done';
            trace.steps.push({
                index: i + 1,
                decidedAt: new Date().toISOString(),
                action_type: 'done',
                description: step.description || null,
                answer_text: step.answer_text || null,
                screenshot_base64: screenshotBase64,
                executed: true,
                executionError: null,
            });
            break;
        }

        if (!EXEMPT_FROM_REPEAT_CHECK.has(step.action_type) && sameAction(step, lastAction)) {
            // Either the guard above didn't apply (shouldn't happen given
            // the check that gates it) or the corrective re-ask still came
            // back identical (or, for click, still within the same
            // near-miss cluster) — genuinely stuck, not just transiently
            // repeating. Stop instead of burning the rest of the budget.
            finalAnswer = `Stuck repeating the same action ("${step.description || step.action_type}") even after a corrective retry — stopping instead of wasting the remaining steps.`;
            stopReason = 'stuck_repeating';
            trace.steps.push({
                index: i + 1,
                decidedAt: new Date().toISOString(),
                action_type: step.action_type,
                description: step.description || null,
                point: step.point || null,
                text: step.text || null,
                app_name: step.app_name || null,
                key: step.key || null,
                button: step.button || null,
                double: step.double || null,
                direction: step.direction || null,
                amount: step.amount || null,
                wait_ms: step.wait_ms || null,
                url: step.url || null,
                ref: step.ref || null,
                screenshot_base64: screenshotBase64,
                executed: false,
                executionError: 'Skipped — identical to the previous action even after a corrective retry.',
            });
            break;
        }
        lastAction = step;

        progressText.textContent = step.description || `Step ${i + 1}…`;

        const stepRecord = {
            index: i + 1,
            decidedAt: new Date().toISOString(),
            action_type: step.action_type,
            description: step.description || null,
            point: step.point || null,
            text: step.text || null,
            app_name: step.app_name || null,
            key: step.key || null,
            button: step.button || null,
            double: step.double || null,
            direction: step.direction || null,
            amount: step.amount || null,
            wait_ms: step.wait_ms || null,
            url: step.url || null,
            ref: step.ref || null,
            browserSnapshotError,
            screenshot_base64: screenshotBase64,
            executed: false,
            executionError: null,
        };
        trace.steps.push(stepRecord);

        try {
            if (step.action_type === 'click' && step.point) {
                // Gemini's native format is [y, x] normalized 0-1000 — same
                // convention already validated in storyboard mode.
                const yNorm = step.point[0] / 1000;
                const xNorm = step.point[1] / 1000;
                await invoke('execute_click', { xNorm, yNorm, button: step.button || null, double: step.double || false });
            } else if (step.action_type === 'type_text' && step.text) {
                // false: don't restore the pre-hotkey window's focus — this
                // step should type into whatever the sequence itself just
                // focused (e.g. Notepad after opening it), not yank focus
                // back to whatever was open before the hotkey was pressed.
                await invoke('execute_type_text', { text: step.text, restoreOriginalFocus: false });
            } else if (step.action_type === 'open_app' && step.app_name) {
                await invoke('execute_open_app', { appName: step.app_name });
            } else if (step.action_type === 'key_press' && step.key) {
                await invoke('execute_key_press', { key: step.key });
            } else if (step.action_type === 'scroll' && step.direction) {
                await invoke('execute_scroll', { direction: step.direction, amount: step.amount || null });
            } else if (step.action_type === 'wait') {
                // No Rust call — the pause itself happens below via settleMs.
            } else if (step.action_type === 'browser_open') {
                await invoke('start_browser_session');
                browserSessionActive = true;
            } else if (step.action_type === 'browser_navigate' && step.url) {
                await invoke('browser_navigate', { url: step.url });
            } else if (step.action_type === 'browser_click' && step.ref) {
                await invoke('browser_click', { reference: step.ref });
            } else if (step.action_type === 'browser_type' && step.ref) {
                await invoke('browser_type', { reference: step.ref, text: step.text || '' });
            } else if (step.action_type === 'browser_close') {
                await invoke('close_browser_session');
                browserSessionActive = false;
            }
            stepRecord.executed = true;
        } catch (e) {
            console.error('Step execution failed:', e);
            stepRecord.executionError = String(e);
        }

        completedSteps.push(step.description || step.action_type);
        // Launching an app is much slower to actually render than a
        // click/type/key press — the fixed delay wasn't enough for it in
        // testing (a fresh screenshot could still show the desktop/Start
        // menu, mid-launch), which made the model think the open failed and
        // repeat it. Rust's execute_open_app also grew its own internal
        // settle time; this is on top of that, before the NEXT step's
        // screenshot is taken. 'wait' honors the model's own requested
        // duration (clamped 300-3000ms server-side already) instead of the
        // default settle time.
        const settleMs = step.action_type === 'open_app'
            ? 2200
            : step.action_type === 'wait'
                ? (step.wait_ms || 1000)
                : MULTI_STEP_STEP_DELAY_MS;
        await new Promise((r) => setTimeout(r, settleMs));
    }

    if (requestId !== activeRequestId) { await closeBrowserIfOpen(); finishAgentTrace(trace, 'aborted', null, source); return; } // aborted during the final delay

    // Deliberately NOT closing the browser here for done/max_steps/
    // stuck_repeating/error — confirmed for real: a task whose whole point
    // was "open a browser and show me Wikipedia" had its browser closed
    // out from under it the instant "done" fired, destroying the actual
    // deliverable. Only a genuine mid-run abort (the four spots above,
    // where the user cancelled the automation itself) should force-close;
    // every other ending leaves the window open for the user to see or
    // keep using. A stray leftover session from a PAST run is instead
    // cleaned up at the START of the next one (see the top of this
    // function), so nothing leaks across unrelated tasks either.
    progressPill.classList.add('hidden');

    if (!finalAnswer) {
        finalAnswer = `Stopped after ${MULTI_STEP_MAX_STEPS} steps without finishing — try a narrower request.`;
        stopReason = stopReason || 'max_steps';
    }
    finishAgentTrace(trace, stopReason || 'max_steps', finalAnswer, source);

    // No TTS narration for the multi-step summary yet — deliberate v1 scope
    // cut, not an oversight; text-only final answer, same dismiss-timing
    // math as a spoken-off normal answer.
    getOrCreateTooltip();
    document.getElementById('answer-text').textContent = finalAnswer;
    document.getElementById('answer-caret').classList.add('hidden');
    if (closeTimer) clearTimeout(closeTimer);
    const wordCount = finalAnswer.split(/\s+/).length;
    closeTimer = setTimeout(() => dismissOverlay(), Math.max(15000, (wordCount / 2.5) * 1000 + 4000));
}

btnSubmit.addEventListener('click', async () => {
    if (!currentRect) return;
    // Snapshot: currentRect is a shared global that Escape, a new selection,
    // or a primary-hotkey press elsewhere can null out while we're awaiting
    // the backend. Reading currentRect again after the await (as this used
    // to) could hand renderResponse a null rect and throw.
    const rect = currentRect;
    const requestId = ++activeRequestId;

    const rawQuery = queryInput.value.trim();
    const agentMatch = rawQuery.match(/^agent:\s*(.*)$/i);

    btnSubmit.disabled = true;
    btnSubmit.innerText = agentMatch ? "Queueing..." : "Processing...";
    btnCancel.disabled = true;

    img.style.display = 'none';
    selectionBox.style.display = 'none';
    toolbar.classList.add('hidden');

    const appWindow = Window.getCurrent();
    await appWindow.hide();

    try {
        let response;
        let agentTaskDescription = null;
        if (agentMatch) {
            agentTaskDescription = agentMatch[1] || "Analyze this UI area for agent actions";
            response = await runAgentTask(agentTaskDescription, 'region');
        } else {
            captureTelemetry('region_select_used', {});
            response = await invoke('process_crop', {
                rect,
                query: rawQuery || null,
                requestId: String(requestId)
            });
            trackQueryOutcome('region', response.answer_text, 'region');
        }

        if (requestId !== activeRequestId) return; // superseded while we were waiting

        // Show window again to render the result
        await appWindow.setIgnoreCursorEvents(true);
        await appWindow.show();
        await appWindow.setFocus();
        await enableEscapeDismiss();

        if (response.multi_step_plan) {
            await runMultiStepLoop(agentTaskDescription, response.multi_step_plan, 'region');
            return;
        }

        await confirmProposedActionIfAny(response.proposed_action);
        if (requestId !== activeRequestId) return; // could've been superseded during the confirm wait

        renderResponse(response, rect);
    } catch (error) {
        if (requestId !== activeRequestId) return;

        console.error("Error processing request:", error);
        // Not resetSelection() here: that re-shows the frozen full-screen
        // screenshot behind the toast. The next region capture resets it.
        await showOverlayError(`${error}`);
    } finally {
        btnSubmit.disabled = false;
        btnSubmit.innerText = "Process";
        btnCancel.disabled = false;
    }
});

// Shared dismiss path for the answer tooltip: auto-timeout, Escape, and the
// global-shortcut Escape all funnel through here so the window always ends
// up hidden and non-ignoring (ready for the next hotkey press).
async function dismissOverlay() {
    if (closeTimer) {
        clearTimeout(closeTimer);
        closeTimer = null;
    }

    // Invalidate any request still in flight — without this, a response (or
    // stream chunk) that arrives after the user has already dismissed would
    // still pass the requestId check (no *newer* request has started) and
    // re-show the window with a stale answer.
    activeRequestId++;
    stopExplainSession();
    cancelExplainResumeKey();

    const tooltip = document.getElementById('answer-tooltip');
    if (tooltip) tooltip.remove();
    document.getElementById('storyboard-bar').classList.add('hidden');
    setExplainHint(null);
    clearStoryboardShapes();
    document.getElementById('action-confirm-box').classList.add('hidden');
    document.getElementById('action-running-pill').classList.add('hidden');
    document.getElementById('multistep-confirm-box').classList.add('hidden');
    document.getElementById('multistep-progress-pill').classList.add('hidden');
    voicePill.classList.add('hidden');
    loadingIndicator.classList.add('hidden');
    if (errorTimer) { clearTimeout(errorTimer); errorTimer = null; }
    errorToast.classList.add('hidden');

    invoke('stop_speech').catch((e) => console.error("Failed to stop speech:", e));
    stopSpeakingIndicator();

    const appWindow = Window.getCurrent();
    await appWindow.hide();
    await appWindow.setIgnoreCursorEvents(false);
    await disableEscapeDismiss();
}

// Backend clamps pointer_target to [0, 1] before it's sent, but that's not a
// hard contract on what Gemini actually returns — defend here too, since an
// unclamped value multiplied into rect.width/height can throw the tooltip
// thousands of px off-screen (silent, no error, just nothing visible).
const clampUnit = (n) => Math.max(0, Math.min(1, Number(n) || 0));

function renderResponse(response, rect, explainFollowUp = null) {
    // Remove any leftover marker from a previous cycle
    const oldMarker = document.getElementById('pointer-marker');
    if (oldMarker) oldMarker.remove();

    // Calculate position
    let targetX = rect.x + (rect.width / 2);
    let targetY = rect.y + (rect.height / 2);

    if (response.pointer_target) {
        // x_norm and y_norm are relative to the crop!
        targetX = rect.x + (clampUnit(response.pointer_target.x_norm) * rect.width);
        targetY = rect.y + (clampUnit(response.pointer_target.y_norm) * rect.height);

        // Render marker
        const marker = document.createElement('div');
        marker.id = 'pointer-marker';
        marker.className = 'pointer-marker';
        marker.style.left = targetX + 'px';
        marker.style.top = targetY + 'px';
        container.appendChild(marker);
    }

    // Reuse the tooltip the streaming listener already built up live, if any
    // (falls back to creating one — e.g. a response with zero chunks).
    // No close button on the bubble itself: the window runs with
    // setIgnoreCursorEvents(true) while the answer is shown (deliberate
    // "fully click-through" behavior so the overlay never blocks the app
    // underneath), which means the OS drops all mouse events before they
    // reach the webview — a close button here couldn't be clicked. Esc is
    // the dismiss path. Position is fixed via CSS (top-anchored, centered)
    // rather than anchored to pointer_target — anchoring next to it risked
    // pushing the box past the viewport edge (clipped, invisible, no error)
    // whenever the model's coordinate landed near a corner.
    getOrCreateTooltip();
    document.getElementById('answer-text').textContent = response.answer_text; // resync: authoritative final text
    document.getElementById('answer-caret').classList.add('hidden');

    // Word-count estimate — the real dismiss timer only when speech is
    // disabled/fails; the instant we confirm speech IS playing (below), this
    // gets cancelled outright rather than left running. It used to only get
    // cancelled once narration finished, which meant it could still fire on
    // its own short schedule while a longer message was still being spoken —
    // killing both audio and the overlay mid-sentence. Now nothing but real
    // narration end (or its own generous fallback ceiling, see
    // startSpeakingIndicator) decides when a spoken answer dismisses.
    if (closeTimer) clearTimeout(closeTimer);
    // A follow-up asked mid-walkthrough never auto-dismisses: the walkthrough
    // is paused, and once the answer has been shown (and spoken) the user is
    // offered the resume instead.
    const afterAnswer = () => {
        if (explainFollowUp) {
            offerExplainResume(explainFollowUp);
            return;
        }
        if (closeTimer) clearTimeout(closeTimer);
        closeTimer = setTimeout(() => dismissOverlay(), 5000);
    };
    if (!explainFollowUp) {
        const wordCount = response.answer_text ? response.answer_text.split(/\s+/).length : 0;
        const displayMs = Math.max(15000, (wordCount / 2.5) * 1000 + 4000);
        closeTimer = setTimeout(() => dismissOverlay(), displayMs);
    }

    if (response.answer_text) {
        invoke('get_speech_enabled')
            .then(async (enabled) => {
                if (enabled) {
                    // Speech is about to play — the word-count estimate above
                    // no longer applies at all, narration owns dismiss timing
                    // from here. Once it actually finishes (real tts-ended
                    // event, or its own fallback ceiling), give the user a
                    // short moment to glance at the text, then dismiss.
                    if (closeTimer) clearTimeout(closeTimer);
                    const header = document.querySelector('#answer-tooltip .answer-header');
                    await startSpeakingIndicator(response.answer_text, afterAnswer, header);
                    return invoke('speak_text', { text: response.answer_text, voiceId: null });
                }
                if (explainFollowUp) afterAnswer(); // speech is off: offer the resume right away
            })
            .catch((e) => {
                console.error("TTS failed:", e);
                stopSpeakingIndicator();
                if (explainFollowUp) afterAnswer();
            });
    } else if (explainFollowUp) {
        afterAnswer();
    }

    // Hide the selection box and toolbar so the user can see the result clearly
    selectionBox.style.display = 'none';
    toolbar.classList.add('hidden');
}

// Close overlay on Escape
document.addEventListener('keydown', async (e) => {
    if (e.key === 'Escape') {
        await dismissOverlay();
        resetSelection();
    }
});
