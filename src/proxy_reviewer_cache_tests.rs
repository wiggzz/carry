fn reviewer_hint_fixture() -> (ProxyCli, Session) {
    let mut config = reviewer_config();
    let model = resolve_model(
        "gpt-6-luna",
        Route::new("https://api.openai.com/v1/responses", false),
        None,
        None,
        2048,
        0,
    )
    .unwrap()
    .with_scenario_cache_policy();
    config.model_resolution = Some(ResolvedPair {
        schema_version: 1,
        primary: model.clone(),
        reviewer: model,
    });
    (config, semantic_subject())
}

fn reviewer_marker_ends(body: &Value) -> Vec<usize> {
    body["input"]
        .as_array()
        .unwrap()
        .iter()
        .enumerate()
        .filter_map(|(i, item)| {
            item["content"]
                .as_array()
                .is_some_and(|blocks| {
                    blocks
                        .iter()
                        .any(|block| block["prompt_cache_breakpoint"]["mode"] == "explicit")
                })
                .then_some(i + 1)
        })
        .collect()
}

fn observe_reviewer_hint(config: &ProxyCli, session: &mut Session, body: &Value, written: bool) {
    assert!(crate::proxy_cache::observe(
        &mut session.upstream_cache,
        body,
        &json!({"input_tokens":10000,"input_tokens_details":{
            "cached_tokens":if written { 0 } else { 9000 },
            "cache_write_tokens":if written { 9000 } else { 0 }
        }}),
        Some(&config.model_resolution.as_ref().unwrap().reviewer),
        &config.reviewer_cache_auth,
        crate::proxy_cache::ObservationTime::during(now(), now()),
    ));
}

#[test]
fn reviewer_hints_bound_generations_and_do_not_turn_partial_receipts_into_credit() {
    let (config, mut session) = reviewer_hint_fixture();
    let mut written_ends = Vec::new();
    for generation in 0..4 {
        let body = review_body(&config, &session);
        let ends = reviewer_marker_ends(&body);
        let mut expected = written_ends
            .iter()
            .rev()
            .take(2)
            .copied()
            .collect::<Vec<_>>();
        expected.reverse();
        expected.push(*ends.last().unwrap());
        assert_eq!(
            ends, expected,
            "only two previous writes plus the new endpoint"
        );
        written_ends.push(*ends.last().unwrap());
        observe_reviewer_hint(&config, &mut session, &body, true);
        observe_source(&mut session, &format!("append generation {generation}"));
    }
    let body = review_body(&config, &session);
    let before = session
        .upstream_cache
        .iter()
        .filter(|e| e.native_write_tokens.is_some_and(|n| n > 0))
        .map(|e| (e.input_len, e.at, e.ttl_seconds))
        .collect::<Vec<_>>();
    observe_reviewer_hint(&config, &mut session, &body, false);
    session.upstream_cache =
        serde_json::from_slice(&serde_json::to_vec(&session.upstream_cache).unwrap()).unwrap();
    let after = session
        .upstream_cache
        .iter()
        .filter(|e| e.native_write_tokens.is_some_and(|n| n > 0))
        .map(|e| (e.input_len, e.at, e.ttl_seconds))
        .collect::<Vec<_>>();
    assert!(!after.is_empty());
    assert!(
        after.iter().all(|hint| before.contains(hint)),
        "reads never renew hints"
    );
    assert_eq!(
        reviewer_marker_ends(&review_body(&config, &session)),
        reviewer_marker_ends(&body)
    );
    assert_eq!(
        crate::proxy_cache::reusable(
            &session.upstream_cache,
            &body,
            Some(&config.model_resolution.as_ref().unwrap().reviewer),
            &config.reviewer_cache_auth,
            now()
        ),
        0.0,
        "partial receipts with mutable tails cannot earn cache credit"
    );
    for hint in &mut session.upstream_cache {
        hint.at = now().saturating_sub(hint.ttl_seconds);
    }
    assert_eq!(
        reviewer_marker_ends(&review_body(&config, &session)).len(),
        1,
        "expired writes do not place old markers"
    );
}

#[test]
fn reviewer_hint_placement_respects_identity_and_not_mutable_feedback() {
    let (config, mut session) = reviewer_hint_fixture();
    let first = review_body(&config, &session);
    let old = reviewer_marker_ends(&first)[0];
    observe_reviewer_hint(&config, &mut session, &first, true);
    observe_source(&mut session, "appended cold suffix");
    session.review_feedback = json!({"mutable":"changed ledger"});
    assert_eq!(
        reviewer_marker_ends(&review_body(&config, &session))[0],
        old
    );
    assert_eq!(
        reviewer_marker_ends(&review_body(&config, &session)).len(),
        2
    );
    let mut auth = config.clone();
    auth.reviewer_cache_auth = "changed-credential-scope".into();
    assert_eq!(reviewer_marker_ends(&review_body(&auth, &session)).len(), 1);
    let mut route = config.clone();
    route.model_resolution.as_mut().unwrap().reviewer.route =
        Route::new("https://different.example/v1/responses", false);
    assert_eq!(
        reviewer_marker_ends(&review_body(&route, &session)).len(),
        1
    );
    let mut affinity = session.clone();
    affinity.review_context["prompt_cache_key"] = json!("changed-affinity");
    assert_eq!(
        reviewer_marker_ends(&review_body(&config, &affinity)).len(),
        1
    );
    let mut changed_model = config.clone();
    changed_model.classifier_model = "gpt-6-sol".into();
    assert!(
        reviewer_marker_ends(&review_body(&changed_model, &session)).is_empty(),
        "a model-resolution mismatch disables explicit markers"
    );
    changed_model.model_resolution.as_mut().unwrap().reviewer = resolve_model(
        "gpt-6-sol",
        Route::new("https://api.openai.com/v1/responses", false),
        None,
        None,
        2048,
        0,
    )
    .unwrap()
    .with_scenario_cache_policy();
    assert_eq!(
        reviewer_marker_ends(&review_body(&changed_model, &session)).len(),
        1,
        "the supported new model cannot inherit the old model's marker"
    );
    let mut divergent = session.clone();
    divergent.history[0].value["content"] = json!("different stable source");
    assert_eq!(
        reviewer_marker_ends(&review_body(&config, &divergent)).len(),
        1
    );
    let mut disabled = config;
    disabled.classifier_cache_policy = ClassifierCachePolicy::Disabled;
    assert!(reviewer_marker_ends(&review_body(&disabled, &session)).is_empty());
}

#[test]
fn reviewer_attested_gateway_retains_placement_without_billing_authority() {
    let (mut config, mut session) = reviewer_hint_fixture();
    let reviewer = &mut config.model_resolution.as_mut().unwrap().reviewer;
    reviewer.route = Route::new("http://127.0.0.1:12345/review", false);
    let first = review_body(&config, &session);
    let old = reviewer_marker_ends(&first)[0];
    observe_reviewer_hint(&config, &mut session, &first, true);
    observe_source(&mut session, "append on an attested gateway");
    let append = review_body(&config, &session);
    let ends = reviewer_marker_ends(&append);
    assert_eq!(ends.len(), 2);
    assert_eq!(ends[0], old);
    assert_eq!(
        crate::proxy_cache::reusable(
            &session.upstream_cache,
            &append,
            Some(&config.model_resolution.as_ref().unwrap().reviewer),
            &config.reviewer_cache_auth,
            now(),
        ),
        0.0,
        "transport attestation is not billing authority"
    );
}
