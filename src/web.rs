use std::{
    convert::Infallible,
    io::{BufRead, IsTerminal},
    net::{IpAddr, SocketAddr},
    path::Path,
    sync::Arc,
};

use anyhow::{Context, Result};
use axum::{
    Json, Router,
    extract::{Request, State},
    http::{StatusCode, header::HOST, uri::Authority},
    middleware::{self, Next},
    response::{Html, IntoResponse, Sse, sse::Event},
    routing::{get, post},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::sync::{Mutex, Notify, broadcast, mpsc};
use tokio_stream::{Stream, StreamExt, wrappers::BroadcastStream};

use crate::run::{Backend, RunConfig, UserInput, run_interactive_with_events};
use crate::savings::{Trajectory, savings_percent};

const INDEX: &str = include_str!("web/index.html");

#[derive(Clone)]
struct AppState {
    input: mpsc::UnboundedSender<UserInput>,
    events: broadcast::Sender<Value>,
    session_dir: Arc<std::path::PathBuf>,
    status: Arc<Mutex<&'static str>>,
    model: String,
    reasoning_effort: String,
}

#[derive(Deserialize)]
struct MessageRequest {
    message: String,
    submission_id: Option<String>,
}

#[derive(Serialize)]
struct Session {
    state: &'static str,
    model: String,
    reasoning_effort: String,
}

pub async fn serve(
    address: SocketAddr,
    config: RunConfig,
    backend: Backend,
    open_browser: bool,
) -> Result<()> {
    anyhow::ensure!(address.ip().is_loopback(), "web UI must bind to loopback");
    let (input, receiver) = mpsc::unbounded_channel();
    let (events, _) = broadcast::channel(256);
    let shutdown = Arc::new(Notify::new());
    let shutdown_runner = shutdown.clone();
    // Keep a served session controllable from the terminal as well as the browser.
    let console_input = input.clone();
    if std::io::stdin().is_terminal() {
        std::thread::spawn(move || {
            for line in std::io::stdin().lock().lines() {
                let Ok(line) = line else { break };
                let line = line.trim();
                if line.is_empty() {
                    continue;
                }
                let command = if matches!(line, "/exit" | "/quit") {
                    UserInput::Exit
                } else if line == "/help" {
                    eprintln!("Commands: /help, /quit, /exit");
                    continue;
                } else {
                    UserInput::Message {
                        message: line.to_owned(),
                        submission_id: None,
                    }
                };
                if console_input.send(command).is_err() {
                    break;
                }
                if matches!(line, "/exit" | "/quit") {
                    break;
                }
            }
        });
    }
    let state = AppState {
        input,
        events: events.clone(),
        session_dir: Arc::new(config.session_dir.clone()),
        status: Arc::new(Mutex::new("waiting")),
        model: config.model.clone(),
        reasoning_effort: config.reasoning_effort.clone(),
    };
    let runner_state = state.clone();
    tokio::spawn(async move {
        let mut receiver = receiver;
        let Some(first_input) = receiver.recv().await else {
            shutdown_runner.notify_one();
            return;
        };
        let (prompt, initial_submission_id) = match first_input {
            UserInput::Message {
                message,
                submission_id,
            } => (message, submission_id),
            UserInput::Exit => {
                *runner_state.status.lock().await = "finished";
                let _ = runner_state
                    .events
                    .send(json!({"event":"session_ended", "data":{"success":true}}));
                shutdown_runner.notify_one();
                return;
            }
        };
        *runner_state.status.lock().await = "running";
        let _ = runner_state
            .events
            .send(json!({"event":"session_started", "data":{"prompt":prompt}}));
        let mut config = config;
        config.prompt = prompt.clone();
        let outcome = run_interactive_with_events(
            config,
            backend,
            receiver,
            runner_state.events.clone(),
            initial_submission_id,
        )
        .await;
        let completed = outcome.as_ref().is_ok_and(|outcome| outcome.completed);
        *runner_state.status.lock().await = if completed { "finished" } else { "failed" };
        let _ = runner_state
            .events
            .send(json!({"event":"session_ended", "data":{"success":completed}}));
        shutdown_runner.notify_one();
    });
    let listener = tokio::net::TcpListener::bind(address).await?;
    let bound = listener.local_addr()?;
    let app = Router::new()
        .route("/", get(index))
        .route("/healthz", get(health))
        .route("/api/v1/session", get(session))
        .route("/api/v1/messages", post(message))
        .route("/api/v1/events", get(sse_events))
        .with_state(state)
        .layer(middleware::from_fn_with_state(
            bound,
            require_local_authority,
        ));
    let url = format!("http://{bound}");
    eprintln!("carry web UI: {url}");
    if open_browser {
        crate::auth::open_browser(&url);
    }
    axum::serve(listener, app)
        .with_graceful_shutdown(async move { shutdown.notified().await })
        .await?;
    Ok(())
}

fn is_local_authority(authority: &Authority, bound: SocketAddr) -> bool {
    let host = authority.host();
    let address = host.trim_start_matches('[').trim_end_matches(']');
    (host.eq_ignore_ascii_case("localhost")
        || address.parse::<IpAddr>().is_ok_and(|ip| ip == bound.ip()))
        && !authority.as_str().contains('@')
        && authority
            .port_u16()
            .or_else(|| (authority.as_str() == host).then_some(80))
            == Some(bound.port())
}

async fn require_local_authority(
    State(bound): State<SocketAddr>,
    request: Request,
    next: Next,
) -> impl IntoResponse {
    let mut host_headers = request.headers().get_all(HOST).iter();
    let host = host_headers.next();
    let authority = request.uri().authority();
    let header_allowed = host.is_none_or(|value| {
        value
            .to_str()
            .ok()
            .and_then(|text| text.parse::<Authority>().ok())
            .is_some_and(|value| is_local_authority(&value, bound))
    });
    if (host.is_none() && authority.is_none())
        || host_headers.next().is_some()
        || !header_allowed
        || authority.is_some_and(|value| !is_local_authority(value, bound))
    {
        return StatusCode::MISDIRECTED_REQUEST.into_response();
    }
    next.run(request).await
}

async fn index() -> Html<&'static str> {
    Html(INDEX)
}
async fn health() -> &'static str {
    "ok\n"
}
async fn session(State(state): State<AppState>) -> Json<Session> {
    Json(Session {
        state: *state.status.lock().await,
        model: state.model.clone(),
        reasoning_effort: state.reasoning_effort.clone(),
    })
}
async fn message(
    State(state): State<AppState>,
    Json(request): Json<MessageRequest>,
) -> impl IntoResponse {
    let message = request.message.trim();
    if message.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"message must not be empty"})),
        )
            .into_response();
    }
    // Keep the lifecycle lock through the enqueue.  Otherwise the runner can
    // observe the session ending after this check but before the message is
    // submitted, producing a successful response for input that nobody reads.
    let status = state.status.lock().await;
    if *status == "finished" || *status == "failed" {
        return (
            StatusCode::CONFLICT,
            Json(json!({"error":"session has ended"})),
        )
            .into_response();
    }
    if state
        .input
        .send(UserInput::Message {
            message: message.to_owned(),
            submission_id: request.submission_id,
        })
        .is_err()
    {
        return (
            StatusCode::CONFLICT,
            Json(json!({"error":"session is unavailable"})),
        )
            .into_response();
    }
    (StatusCode::ACCEPTED, Json(json!({"accepted":true}))).into_response()
}
async fn sse_events(
    State(state): State<AppState>,
) -> Result<Sse<impl Stream<Item = Result<Event, Infallible>>>, (StatusCode, Json<Value>)> {
    // Subscribe before reading the trace. Events emitted while the history is being
    // replayed remain buffered by the broadcast receiver instead of being lost in
    // the snapshot/live handoff.
    let live_receiver = state.events.subscribe();
    let history = load_trace(&state.session_dir).map_err(|error| {
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": format!("failed to load session trace: {error:#}")})),
        )
    })?;
    let highest_replayed_sequence = history
        .iter()
        .filter_map(|event| event["seq"].as_u64())
        .max()
        .unwrap_or_default();
    let history = history.into_iter().map(Ok).chain(std::iter::once(Ok(json!({
        "event": "history_complete",
        "data": {}
    }))));
    let history = tokio_stream::iter(history);
    let live = BroadcastStream::new(live_receiver).filter_map(move |event| match event {
        Ok(value) if should_emit_live_event(&value, highest_replayed_sequence) => Some(Ok(value)),
        Ok(_) | Err(_) => None,
    });
    let mut trajectory = Trajectory::with_model(state.model.clone());
    let stream = history
        .chain(live)
        .map(move |event: Result<Value, Infallible>| {
            event.map(|mut value| {
                augment_event(&mut trajectory, &mut value);
                Event::default().json_data(value).expect("event is JSON")
            })
        });
    Ok(Sse::new(stream))
}

fn augment_event(trajectory: &mut Trajectory, value: &mut Value) {
    if let Some(estimate) = trajectory.record(value) {
        if !value["data"].is_object() {
            value["data"] = json!({});
        }
        value["data"]["estimated_savings_usd"] = json!(estimate.priced.then_some(estimate.savings));
        value["data"]["estimated_savings_percent"] = json!(if estimate.priced {
            savings_percent(estimate.savings, estimate.carry_cost)
        } else {
            None
        });
        value["data"]["estimated_pi_compactions"] = json!(estimate.pi_compactions);
        value["data"]["observed_modeled_cost_usd"] = json!(estimate.observed_cost);
        value["data"]["observed_cost_complete"] = json!(estimate.observed_priced);
        value["data"]["cost_coverage"] = json!(estimate.coverage);
        value["data"]["scenario_assumptions"] = json!(trajectory.scenario);
    }
}

fn should_emit_live_event(event: &Value, highest_replayed_sequence: u64) -> bool {
    event
        .get("seq")
        .and_then(Value::as_u64)
        .is_none_or(|sequence| sequence > highest_replayed_sequence)
}

fn load_trace(session_dir: &Path) -> Result<Vec<Value>> {
    let path = session_dir.join("trace.jsonl");
    if !path.exists() {
        return Ok(Vec::new());
    }
    std::fs::read_to_string(&path)
        .with_context(|| format!("failed to read session trace: {}", path.display()))?
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(serde_json::from_str)
        .collect::<serde_json::Result<Vec<_>>>()
        .with_context(|| format!("invalid JSON in session trace: {}", path.display()))
}

#[cfg(test)]
mod savings_tests {
    use super::*;
    #[test]
    fn augmentation_clears_unknown_pricing_and_updates_terminal_summary() {
        let mut t = Trajectory::with_model("gpt-6-sol".into());
        let mut request =
            json!({"event":"model_request","data":{"request":{"input":["a ".repeat(240000)]}}});
        augment_event(&mut t, &mut request);
        let mut response = json!({"event":"model_response","data":{"usage_source":"normalized","usage":{"input_tokens":240000,"output_tokens":20000},"raw":{"output":"a ".repeat(20000)}}});
        augment_event(&mut t, &mut response);
        assert!(response["data"]["estimated_savings_usd"].is_number());
        let mut finished = json!({"event":"run_finished","data":{}});
        augment_event(&mut t, &mut finished);
        assert_eq!(finished["data"]["estimated_pi_compactions"], 1);
        assert!(finished["data"]["estimated_savings_usd"].as_f64().unwrap() > 0.0);
        let mut unknown = json!({"event":"session_resumed","data":{"model":"unsupported"}});
        augment_event(&mut t, &mut unknown);
        assert_eq!(
            unknown["data"].get("estimated_savings_usd"),
            Some(&Value::Null)
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn web_authority_matches_the_loopback_listener() {
        let bound = "127.0.0.1:8123".parse().unwrap();
        for permitted in ["127.0.0.1:8123", "localhost:8123", "LOCALHOST:8123"] {
            assert!(is_local_authority(&permitted.parse().unwrap(), bound));
        }
        for not_permitted in ["example.invalid:8123", "127.0.0.1:80", "localhost"] {
            assert!(!is_local_authority(&not_permitted.parse().unwrap(), bound));
        }
        let standard_port = "127.0.0.1:80".parse().unwrap();
        assert!(is_local_authority(
            &"localhost".parse().unwrap(),
            standard_port
        ));
    }
    #[test]
    fn live_handoff_skips_replayed_events_but_keeps_ephemeral_progress() {
        assert!(!should_emit_live_event(&json!({"seq": 7}), 7));
        assert!(should_emit_live_event(&json!({"seq": 8}), 7));
        assert!(should_emit_live_event(
            &json!({"event": "model_progress"}),
            7
        ));
    }

    #[test]
    fn browser_reconnect_deduplicates_durable_events() {
        let output = std::process::Command::new("node")
            .arg("tests/web_replay.cjs")
            .current_dir(env!("CARGO_MANIFEST_DIR"))
            .output()
            .expect("Node.js is required to execute the browser replay regression");
        assert!(
            output.status.success(),
            "browser replay regression failed:\n{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }

    #[tokio::test]
    async fn session_endpoint_exposes_selected_model_before_run() {
        let (input, _) = mpsc::unbounded_channel();
        let (events, _) = broadcast::channel(1);
        let state = AppState {
            input,
            events,
            session_dir: Arc::new(std::path::PathBuf::from("unused")),
            status: Arc::new(Mutex::new("waiting")),
            model: "gpt-6-luna".to_owned(),
            reasoning_effort: "high".to_owned(),
        };
        let Json(session) = session(State(state)).await;
        assert_eq!(session.state, "waiting");
        assert_eq!(session.model, "gpt-6-luna");
        assert_eq!(session.reasoning_effort, "high");
    }

    #[tokio::test]
    async fn message_endpoint_enqueues_nonempty_input() {
        let (input, mut receiver) = mpsc::unbounded_channel();
        let (events, _) = broadcast::channel(1);
        let state = AppState {
            input,
            events,
            session_dir: Arc::new(std::path::PathBuf::from("unused")),
            status: Arc::new(Mutex::new("waiting")),
            model: "scripted".to_owned(),
            reasoning_effort: "medium".to_owned(),
        };

        let response = message(
            State(state),
            Json(MessageRequest {
                message: "  steer right  ".to_owned(),
                submission_id: Some("submission-123".to_owned()),
            }),
        )
        .await
        .into_response();

        assert_eq!(response.status(), StatusCode::ACCEPTED);
        assert!(matches!(
            receiver.recv().await,
            Some(UserInput::Message { message, submission_id })
                if message == "steer right" && submission_id.as_deref() == Some("submission-123")
        ));
    }

    #[test]
    fn trace_loader_replays_existing_session_events() {
        let temp = tempfile::tempdir().unwrap();
        std::fs::write(
            temp.path().join("trace.jsonl"),
            "{\"event\":\"human_message\"}\n",
        )
        .unwrap();
        assert_eq!(
            load_trace(temp.path()).unwrap(),
            vec![json!({"event":"human_message"})]
        );
    }
}
