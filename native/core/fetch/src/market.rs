use serde_json::Value;

/// Select a listing by chart name, falling back to the native ID only if
/// no chart name matches. The caller supplies the name without a source prefix.
pub fn select<'a>(items: &'a [Value], query: &str) -> Result<&'a Value, String> {
    if query.trim().is_empty() {
        return Err("market name is blank".into());
    }

    let mut chart = None;
    let mut native = None;
    let mut ambiguous_native = false;
    for (index, item) in items.iter().enumerate() {
        let name = |field: &str| {
            item.get(field)
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
                .ok_or_else(|| {
                    format!(
                        "invalid market listing {}: expected nonblank text for '{field}'",
                        index + 1
                    )
                })
        };
        let tv = name("tv")?;
        let id = name("id")?;
        if tv.eq_ignore_ascii_case(query) && chart.replace(item).is_some() {
            return Err(format!("ambiguous market '{query}': multiple chart names match"));
        }
        // Several instruments can share an ID even when a chart is unique.
        if id.eq_ignore_ascii_case(query) && native.replace(item).is_some() {
            ambiguous_native = true;
        }
    }

    if chart.is_none() && ambiguous_native {
        return Err(format!("ambiguous market '{query}': multiple native IDs match"));
    }
    let item = chart.or(native).ok_or_else(|| unknown_market(items, query))?;
    if let Some(fault) = item.get("fault") {
        let message = fault.as_str().filter(|s| !s.trim().is_empty())
            .ok_or_else(|| format!("invalid listing fault for '{query}'"))?;
        return Err(format!("{}: {message}", item["tv"].as_str().unwrap_or(query)));
    }
    Ok(item)
}

fn unknown_market(items: &[Value], query: &str) -> String {
    #[derive(Eq, Ord, PartialEq, PartialOrd)]
    enum Rank {
        Base(usize),
        Contains,
        OtherKind,
        Typo(usize),
    }
    const QUOTES: [&str; 3] = ["USDT", "USDC", "USD"];

    let typed = query.to_ascii_uppercase();
    let stem = typed.strip_suffix(".P").unwrap_or(&typed);
    let mut nearby = Vec::new();
    for item in items.iter().filter(|item| item.get("fault").is_none()) {
        let Some(tv) = item["tv"].as_str() else { continue };
        let upper = tv.to_ascii_uppercase();
        let name = upper.strip_suffix(".P").unwrap_or(&upper);
        // A chart prefix alone could also be the start of a longer coin.
        let base = item["base"].as_str().unwrap_or_default();
        let rank = if !stem.is_empty() && base.eq_ignore_ascii_case(stem) {
            let quote = item["quote"].as_str().unwrap_or_default();
            let priority = QUOTES.iter().position(|q| quote.eq_ignore_ascii_case(q));
            Rank::Base(priority.unwrap_or(QUOTES.len()))
        } else if !stem.is_empty() && name.contains(stem) {
            // An exact chart would already have been selected, so an
            // equal stem here is the other kind of the same market.
            if name == stem { Rank::OtherKind } else { Rank::Contains }
        } else if let Some(distance) = edit_distance(query, tv, 2) {
            Rank::Typo(distance)
        } else {
            continue;
        };
        nearby.push((rank, upper, tv, item["kind"].as_str()));
        // The same chart can have different ranks. Keep its best listing first.
        nearby.sort_unstable_by(|a, b| a.1.cmp(&b.1).then_with(|| a.cmp(b)));
        nearby.dedup_by(|a, b| a.1 == b.1);
        nearby.sort_unstable();
        nearby.truncate(5);
    }
    let mut message = format!("unknown market '{query}'");
    if !nearby.is_empty() {
        let names: Vec<_> = nearby
            .into_iter()
            .map(|(rank, _, tv, kind)| match (rank, kind) {
                (Rank::OtherKind, Some(kind)) => format!("{tv} ({kind})"),
                _ => tv.to_owned(),
            })
            .collect();
        message.push_str(". Similar names: ");
        message.push_str(&names.join(", "));
    }
    message
}

// Follow only insertions, deletions and substitutions within the two-edit
// budget. Long common prefixes need neither recursion nor a distance matrix.
fn edit_distance(mut a: &str, mut b: &str, budget: usize) -> Option<usize> {
    if budget == 0 {
        return a.eq_ignore_ascii_case(b).then_some(0);
    }
    while let (Some(x), Some(y)) = (a.chars().next(), b.chars().next()) {
        let rest_a = &a[x.len_utf8()..];
        let rest_b = &b[y.len_utf8()..];
        if !x.eq_ignore_ascii_case(&y) {
            return [
                edit_distance(rest_a, b, budget - 1),
                edit_distance(a, rest_b, budget - 1),
                edit_distance(rest_a, rest_b, budget - 1),
            ]
            .into_iter()
            .flatten()
            .min()
            .map(|cost| cost + 1);
        }
        a = rest_a;
        b = rest_b;
    }
    let remaining = a.chars().chain(b.chars()).take(budget + 1).count();
    (remaining <= budget).then_some(remaining)
}

#[cfg(test)]
mod tests {
    use super::select;
    use serde_json::{json, Value};

    fn both_orders(mut items: Vec<Value>, check: impl Fn(&[Value])) {
        check(&items);
        items.reverse();
        check(&items);
    }

    #[test]
    fn chart_names_take_priority_over_shared_native_ids() {
        let spot = json!({"id":"ICEUSD", "tv":"ICEUSD", "kind":"spot"});
        let perpetual = json!({"id":"ICEUSD", "tv":"ICEUSD.P", "kind":"perpetual"});
        let snow = json!({"id":"SNOW-USD", "tv":"SNOWUSD", "kind":"spot"});
        let mut listings = vec![spot.clone(), perpetual.clone(), snow.clone()];
        both_orders(listings.clone(), |items| {
            assert_eq!(select(items, "iceusd"), Ok(&spot));
            assert_eq!(select(items, "ICEUSD.P"), Ok(&perpetual));
            assert_eq!(select(items, "snowusd"), Ok(&snow));
            assert_eq!(select(items, "SNOW-USD"), Ok(&snow));
            assert_eq!(select(items, "sNow-usD"), Ok(&snow));
            assert_eq!(
                select(items, "SNOWUS").unwrap_err(),
                "unknown market 'SNOWUS'. Similar names: SNOWUSD"
            );
        });

        let extra = json!({"id":"IC-EUSD", "tv":"ICEUSD", "kind":"spot"});
        listings.push(extra.clone());
        both_orders(listings, |items| {
            assert_eq!(
                select(items, "ICEUSD").unwrap_err(),
                "ambiguous market 'ICEUSD': multiple chart names match"
            );
            assert_eq!(select(items, "IC-EUSD"), Ok(&extra));
        });
    }

    #[test]
    fn a_unique_native_id_cannot_resolve_a_chart_collision() {
        both_orders(
            vec![json!({"id":"AX", "tv":"ax"}), json!({"id":"B", "tv":"AX"})],
            |items| {
                assert_eq!(
                    select(items, "AX").unwrap_err(),
                    "ambiguous market 'AX': multiple chart names match"
                );
            },
        );
    }

    #[test]
    fn a_native_id_also_has_to_be_unique() {
        both_orders(
            vec![json!({"id":"A-X", "tv":"AX"}), json!({"id":"a-x", "tv":"AX.P"})],
            |items| {
                assert_eq!(
                    select(items, "a-X").unwrap_err(),
                    "ambiguous market 'a-X': multiple native IDs match"
                );
            },
        );
    }

    #[test]
    fn named_faults_cannot_be_selected_or_suggested() {
        let good = json!({"id":"FOG-USD", "tv":"FOGUSD"});
        let bad = json!({"id":"ICE-USD", "tv":"ICEUSD.P", "fault":"Missing size step."});
        both_orders(vec![good.clone(), bad], |items| {
            assert_eq!(select(items, "fog-usd"), Ok(&good));
            for query in ["iceusd.p", "ICE-USD"] {
                assert_eq!(select(items, query).unwrap_err(), "ICEUSD.P: Missing size step.");
            }
            assert_eq!(select(items, "ICEUSDP").unwrap_err(), "unknown market 'ICEUSDP'");
        });
    }

    #[test]
    fn a_broken_chart_does_not_fall_back_to_a_different_instrument() {
        let spot = json!({"id":"XY", "tv":"XY", "fault":"Unknown base."});
        let perpetual = json!({"id":"XY", "tv":"XY.P"});
        both_orders(vec![spot, perpetual.clone()], |items| {
            assert_eq!(select(items, "xy").unwrap_err(), "XY: Unknown base.");
            assert_eq!(select(items, "xy.p"), Ok(&perpetual));
        });
    }

    #[test]
    fn suggestions_never_change_the_spelling_rules() {
        let items = [json!({"id":"BLUE-USD", "tv":"BLUEUSD.P"})];
        assert_eq!(
            select(&items, "blueusdp").unwrap_err(),
            "unknown market 'blueusdp'. Similar names: BLUEUSD.P"
        );
        assert_eq!(
            select(&items, "BLUE_USD").unwrap_err(),
            "unknown market 'BLUE_USD'"
        );
        assert_eq!(select(&[], "Q").unwrap_err(), "unknown market 'Q'");
    }

    fn charts(names: &[&str]) -> Vec<Value> {
        names.iter().map(|name| {
            let kind = if name.ends_with(".P") { "perpetual" } else { "spot" };
            json!({"id":name, "tv":name, "kind":kind})
        }).collect()
    }

    #[test]
    fn base_markets_come_before_quote_matches_and_longer_coins() {
        for (base, suffix, query) in [("RIME", "", "rime"), ("SNOW", ".P", "sNow.p")] {
            let pair = |coin: &str, quote: &str| {
                json!({
                    "id":format!("{coin}-{quote}"), "tv":format!("{coin}{quote}{suffix}"),
                    "base":coin, "quote":quote
                })
            };
            let mut listings: Vec<_> = ["A", "B", "C", "D", "E", "F"]
                .iter()
                .map(|coin| pair(coin, base))
                .collect();
            listings.push(pair(&format!("{base}A"), "USDT"));
            let mut broken = pair(base, "AAA");
            broken["fault"] = json!("Unknown size step.");
            listings.push(broken);
            for quote in ["EUR", "USD", "USDC", "USDT"] {
                listings.push(pair(base, quote));
            }
            both_orders(listings, |items| {
                let names = format!(
                    "{base}USDT{suffix}, {base}USDC{suffix}, {base}USD{suffix}, \
                     {base}EUR{suffix}, A{base}{suffix}"
                );
                assert_eq!(
                    select(items, query).unwrap_err(),
                    format!("unknown market '{query}'. Similar names: {names}")
                );
                assert_eq!(
                    select(items, &format!("{base}USDT{suffix}")),
                    Ok(&pair(base, "USDT"))
                );
                assert!(select(items, &format!("{base}US{suffix}")).is_err());
            });
        }
    }

    #[test]
    fn suggestions_put_the_typed_name_then_its_other_kind_before_near_misses() {
        let listings = charts(&[
            "RIMEUSDT", "RIMXUSDT.P", "RIMYUSDT.P", "RIMZUSDT.P", "RIMAUSDT.P",
            "10000RIMEUSDT.P", "10000RIMEUSDT.P", "RIMBUSDT.P",
        ]);
        both_orders(listings, |items| {
            assert_eq!(
                select(items, "rimeusdt.p").unwrap_err(),
                "unknown market 'rimeusdt.p'. Similar names: 10000RIMEUSDT.P, \
                 RIMEUSDT (spot), RIMAUSDT.P, RIMBUSDT.P, RIMXUSDT.P"
            );
        });
    }

    #[test]
    fn a_chart_with_two_ranks_keeps_its_best_listing_and_leaves_room_for_five_names() {
        let mut listings = charts(&["FOGUSDT", "AFOG", "SFOG", "TFOG", "UFOG"]);
        listings.push(json!({"id":"FOG-USDT", "tv":"fogusdt", "base":"FOG", "quote":"USDT"}));
        both_orders(listings, |items| {
            assert_eq!(
                select(items, "fog").unwrap_err(),
                "unknown market 'fog'. Similar names: fogusdt, AFOG, SFOG, TFOG, UFOG"
            );
        });
    }

    #[test]
    fn suggestions_are_distinct_and_sorted_by_distance_then_name() {
        let listings = charts(&["FOGGY", "FOX", "FOE", "FOG.P", "FON", "FOD", "FOE", "FOL"]);
        both_orders(listings, |items| {
            assert_eq!(
                select(items, "fog").unwrap_err(),
                "unknown market 'fog'. Similar names: FOGGY, FOG.P (perpetual), FOD, FOE, FOL"
            );
        });
    }

    #[test]
    fn malformed_listings_are_reported_even_after_an_exact_match() {
        let good = json!({"id":"A-B", "tv":"AB"});
        for (bad, field) in [
            (json!(null), "tv"),
            (json!({"id":"X"}), "tv"),
            (json!({"tv":42, "id":"X"}), "tv"),
            (json!({"tv":"", "id":"X"}), "tv"),
            (json!({"tv":"X"}), "id"),
            (json!({"tv":"X", "id":false}), "id"),
            (json!({"tv":"X", "id":"  "}), "id"),
        ] {
            both_orders(vec![good.clone(), bad], |items| {
                let row = if items[0] == good { 2 } else { 1 };
                assert_eq!(
                    select(items, "AB").unwrap_err(),
                    format!("invalid market listing {row}: expected nonblank text for '{field}'")
                );
            });
        }
        assert_eq!(select(&[good], " ").unwrap_err(), "market name is blank");
    }
}
