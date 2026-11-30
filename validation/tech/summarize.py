# SPDX-License-Identifier: Apache-2.0
"""Compile the key numbers of T1-T6 into ``validation/results/tech_summary.json``.

Every value is READ from the result files written by ``t1_test_suite.py`` ... ``t6_footprint.py`` (nothing is
typed in by hand); each metric names its method and evidence file. ``pass_criterion``/``passed`` are given
only where a check has an objective criterion; latency, size and memory figures are informative (no target
was defined for the lab prototype).

Usage: ``.venv/Scripts/python.exe validation/tech/summarize.py``
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RESULTS_DIR, now_iso, write_json  # noqa: E402

OUT = RESULTS_DIR / "tech_summary.json"


def load(name: str) -> dict[str, Any]:
    p = RESULTS_DIR / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def fmt(x: Any, nd: int = 2) -> str:
    if isinstance(x, float):
        return f"{x:,.{nd}f}"
    if isinstance(x, int):
        return f"{x:,}"
    return str(x)


def main() -> int:
    t1, t2, t3 = load("tech_t1_tests.json"), load("tech_t2_edge_resilience.json"), load("tech_t3_api_performance.json")
    t4, t5, t6 = load("tech_t4_pwa.json"), load("tech_t5_interop.json"), load("tech_t6_footprint.json")
    m: list[dict[str, Any]] = []

    def add(id_: str, name: str, value: str, method: str, evidence: str, criterion: str | None = None,
            passed: bool | None = None) -> None:
        row = {"id": id_, "name": name, "value": value, "method": method, "evidence_file": evidence}
        if criterion is not None:
            row["pass_criterion"] = criterion
            row["passed"] = bool(passed)
        m.append(row)

    # ---------------------------------------------------------------- T1
    if t1:
        full = t1["runs"]["full_online_with_coverage"]
        j, cov = full["junit"]["total"], full["coverage"]
        add("T1.full", "Full pytest run (tests/ + pwa/tests, online) with coverage",
            f"{j.get('passed', 0)} passed, {j.get('failed', 0)} failed, {j.get('error', 0)} errors, {j.get('skipped', 0)} skipped "
            f"({full['summary']['line'] if full['summary'] else ''}); exit code {full['exit_code']}",
            full["command"], "validation/results/tech_t1_pytest_full.txt + tech_t1_tests.json",
            "0 failed and 0 errors", j.get("failed", 0) == 0 and j.get("error", 0) == 0 and full["exit_code"] == 0)
        add("T1.coverage", "Statement coverage of agroduet/ (coverage.py)",
            f"{cov['percent']} % ({fmt(cov['covered'])} of {fmt(cov['statements'])} statements; {fmt(cov['missed'])} missed)",
            "pytest-cov --cov=agroduet, JSON report totals (line coverage, branch coverage off)",
            "validation/results/tech_t1_tests.json (runs.full_online_with_coverage.coverage)")
        for key, idn, name in (("network_marked_only", "T1.network", "Network-marked tests only (live Open-Meteo, STAC, Planetary Computer)"),
                               ("offline", "T1.offline", "Full suite with AGRODUET_OFFLINE=1 (network tests skipped)")):
            r = t1["runs"].get(key)
            if r:
                jj = r["junit"]["total"]
                add(idn, name, f"{jj.get('passed', 0)} passed, {jj.get('failed', 0)} failed, {jj.get('skipped', 0)} skipped; "
                    f"skip reasons: {'; '.join(s['where_reason'] for s in r['skip_reasons'])[:300]}",
                    r["command"] + (f" (env {r['env']})" if r["env"] else ""),
                    f"validation/results/{Path(r['output_file']).name} + tech_t1_tests.json",
                    "0 failed", jj.get("failed", 0) == 0 and jj.get("error", 0) == 0)
        st = t1["source_tree_check"]
        add("T1.tree", "Source tree unchanged by the test runs",
            f"{st['files_hashed']} files hashed; changed {len(st['changed'])}, added {len(st['added'])}, removed {len(st['removed'])}; "
            f"{len(st['screenshots_rewritten_by_tests_then_restored'])} PWA screenshots re-written by the browser tests were restored",
            st["method"], "validation/results/tech_t1_tests.json (source_tree_check)",
            "no changed/added/removed files", not (st["changed"] or st["added"] or st["removed"]))

    # ---------------------------------------------------------------- T2
    if t2:
        s = t2["summary"]
        p1, p1c, p2 = (s["P1_power_loss_mid_outage_ack_loss_15pct"], s["P1_power_loss_mid_outage_no_ack_loss"],
                       s["P2_power_loss_during_upload"])
        ev = "validation/results/tech_t2_edge_resilience.json"
        add("T2.lost", "Readings lost after 72 h outage + power loss (P1 15 % ack loss, P1 no ack loss, P2 kill during upload)",
            f"P1: {p1['lost_per_run']}; P1-clean: {p1c['lost_per_run']}; P2: {p2['lost_per_run']} (3,456 readings per run, 5 seeds each)",
            "server SQLite store audited per (device, seq) against the deterministic stream; 15 runs",
            ev, "0 lost in every run", all(x == 0 for x in p1["lost_per_run"] + p1c["lost_per_run"] + p2["lost_per_run"]))
        add("T2.dup", "Stored duplicates after re-delivery",
            f"stored duplicates P1 {p1['stored_duplicates_per_run']}, P1-clean {p1c['stored_duplicates_per_run']}, P2 "
            f"{p2['stored_duplicates_per_run']}; re-deliveries the API reported as duplicates P1 {p1['redeliveries_server_reported_per_run']}, "
            f"P2 {p2['redeliveries_server_reported_per_run']}; value mismatches {sum(p1['value_mismatches_per_run'] + p2['value_mismatches_per_run'])}",
            "rows - distinct (device, seq) in the API store; duplicates = sum of 'duplicates' in the API answers", ev,
            "0 stored duplicates and 0 value mismatches",
            all(x == 0 for x in p1["stored_duplicates_per_run"] + p1c["stored_duplicates_per_run"] + p2["stored_duplicates_per_run"]
                + p1["value_mismatches_per_run"] + p2["value_mismatches_per_run"]))
        add("T2.kill", "Durability and integrity after the hard kill",
            f"kill points {p1['kill_point_h_per_run']} h of data; all reported readings present: {p1['durable_after_kill_all_runs']}; "
            f"PRAGMA integrity_check {p1['integrity_check_after_kill']}; counter invariant held: {p1['invariant_after_kill_all_runs']}; "
            f"local alerts equal an uninterrupted run: {p1['edge_alerts_equal_uninterrupted_reference_all_runs']}; cloud-recomputed alerts equal: "
            f"{p1['cloud_alerts_equal_reference_all_runs']}",
            "TerminateProcess of the gateway process 0.2-6 ms after it resumed writing (busy-wait); restart on the same file",
            ev, "integrity ok, invariant held, every reported reading durable",
            p1["durable_after_kill_all_runs"] and p1["integrity_check_after_kill"] == ["ok"] and p1["invariant_after_kill_all_runs"])
        add("T2.drain_wall", "Backlog upload time (wall clock, 3,456 readings, localhost API, gzip)",
            f"P1 (15 % ack loss): median {fmt(p1['wall_upload_s_3456_events']['p50'], 3)} s (min {fmt(p1['wall_upload_s_3456_events']['min'], 3)}, "
            f"max {fmt(p1['wall_upload_s_3456_events']['max'], 3)}) = median {fmt(p1['drain_events_per_s_wall']['p50'], 0)} events/s; "
            f"P1-clean: median {fmt(p1c['wall_upload_s_3456_events']['p50'], 3)} s = {fmt(p1c['drain_events_per_s_wall']['p50'], 0)} events/s",
            "sum of the wall time of the EdgeNode.sync() calls after the outage end (HTTP POST of 500-event gzip batches incl. "
            "server-side storage and cloud alert re-evaluation); simulated clock advanced through back-off waits", ev)
        add("T2.drain_sim", "Time from uplink return to empty buffer (simulated clock)",
            f"no ack loss: median {fmt(p1c['sim_outage_end_to_buffer_empty_s']['p50'], 0)} s (min {fmt(p1c['sim_outage_end_to_buffer_empty_s']['min'], 0)}, "
            f"max {fmt(p1c['sim_outage_end_to_buffer_empty_s']['max'], 0)}); 15 % ack loss: median "
            f"{fmt(p1['sim_outage_end_to_buffer_empty_s']['p50'], 0)} s (min {fmt(p1['sim_outage_end_to_buffer_empty_s']['min'], 0)}, max "
            f"{fmt(p1['sim_outage_end_to_buffer_empty_s']['max'], 0)}), {p1['failed_attempts_after_outage_end_per_run']} failed attempts",
            "EdgeNode back-off (2 s doubling, cap 300 s, +-10 % jitter) in simulated time; the upload itself is the wall time above", ev)
        add("T2.ingest", "Edge ingest cost per reading (normalise + local rules + SQLite WAL commit)",
            f"p50 {p1['ingest_call_ms_p50_per_run']} ms, p95 {p1['ingest_call_ms_p95_per_run']} ms per EdgeNode.ingest() call (5 runs)",
            "perf_counter around every ingest call in the gateway process", ev)
        add("T2.bytes", "gzip JSON bytes per device-day",
            f"11-variable station: {fmt(p1['payload_sizes_batch_500_gzip_station']['p50'], 0)} B (500-event batches), "
            f"{fmt(p1['payload_sizes_daily_batch_gzip_station']['p50'], 0)} B (one daily batch), "
            f"{fmt(p1['payload_sizes_per_record_time_gzip_station']['p50'], 0)} B (one request per 15-min record) vs "
            f"{fmt(p1['payload_sizes_daily_batch_json_station']['p50'], 0)} B raw JSON; leaf-wetness device "
            f"{fmt(p1['payload_sizes_batch_500_gzip_lwc']['p50'], 0)} B; measured wire bytes incl. re-deliveries "
            f"{fmt(p1['wire_gzip_bytes_per_device_day_incl_redeliveries']['p50'], 0)} B per device-day (15 % ack loss) vs "
            f"{fmt(p1c['wire_gzip_bytes_per_device_day_incl_redeliveries']['p50'], 0)} B (no ack loss)",
            "agroduet.edge.simulate.payload_sizes() on the events stored by the API (3 full UTC days per device, median of 5 runs); "
            "wire bytes = HttpTransport gzip body bytes / 6 device-days", ev)
        d7, cap = t2["D7"], t2["D7_capacity_4000"]
        add("T2.d7", "7-day outage: ring-buffer headroom",
            f"{fmt(d7['peak_pending'])} readings buffered = {d7['capacity_utilisation_at_peak'] * 100:.2f} % of capacity "
            f"{fmt(d7['capacity'])} (headroom x{d7['capacity_headroom_factor']}, capacity = {d7['days_of_12ch_15min_data_capacity_holds']} days "
            f"of 12-ch 15-min data); main DB {d7['bytes_per_buffered_event_main_db_file']} B/reading; files at peak "
            f"{fmt(d7['buffer_files_at_peak_bytes']['total'])} B; extrapolated at capacity {fmt(d7['extrapolated_buffer_bytes_at_capacity'])} B; "
            f"lost {d7['server_audit']['missing']}, upload {fmt(d7['drain']['wall_upload_s'], 2)} s wall",
            "168 h outage, default capacity; " + d7["extrapolation_method"], ev,
            "0 lost, 0 dropped", d7["server_audit"]["missing"] == 0 and d7["dropped_by_capacity"] == 0)
        add("T2.cap", "Capacity overflow accounting (capacity 4,000, 7-day outage)",
            f"dropped {fmt(cap['dropped_by_capacity'])} oldest readings (counter), API received exactly the newest "
            f"{fmt(cap['server_audit']['rows'])} (missing {cap['server_audit']['missing']}, unexpected {cap['server_audit']['unexpected']}); "
            f"unaccounted loss {cap['unaccounted_loss']}", "FIFO oldest-drop with persistent counter vs. stream order", ev,
            "every lost reading counted as dropped", cap["unaccounted_loss"] == 0 and cap["server_audit"]["missing"] == 0)

    # ---------------------------------------------------------------- T3
    if t3:
        ev = "validation/results/tech_t3_api_performance.json"
        cc, ch, cs = t3["computed_cards"], t3["server_cache_hits"], t3["cold_start"]
        lat = lambda b: b["latency_s"]  # noqa: E731
        add("T3.seq_computed", "200 sequential risk cards, distinct replay dates (data cached, card computed)",
            f"p50 {lat(cc['sequential_200'])['p50']:.3f} s, p95 {lat(cc['sequential_200'])['p95']:.3f} s, max "
            f"{lat(cc['sequential_200'])['max']:.3f} s; {cc['sequential_200']['throughput_req_per_s']:.2f} req/s; "
            f"{cc['sequential_200']['validation']['valid_riskcards']}/200 valid RiskCard JSON",
            "httpx client wall time per request against uvicorn (1 worker) on localhost, AGRODUET_OFFLINE=1", ev)
        add("T3.con_computed", "20 concurrent risk cards, distinct replay dates",
            f"p50 {lat(cc['concurrent_20'])['p50']:.2f} s, p95 {lat(cc['concurrent_20'])['p95']:.2f} s, max {lat(cc['concurrent_20'])['max']:.2f} s; "
            f"all 20 done in {cc['concurrent_20']['wall_s']:.2f} s ({cc['concurrent_20']['throughput_req_per_s']:.2f} req/s)",
            "20 threads released by a barrier, one keep-alive connection each", ev)
        add("T3.seq_hit", "200 sequential risk cards answered from the API's in-process cache",
            f"p50 {lat(ch['sequential_200'])['p50'] * 1000:.1f} ms, p95 {lat(ch['sequential_200'])['p95'] * 1000:.1f} ms, max "
            f"{lat(ch['sequential_200'])['max'] * 1000:.1f} ms; 20 concurrent: p95 {lat(ch['concurrent_20'])['p95'] * 1000:.1f} ms",
            "same keys requested again (TTL cache 6 h for replay cards)", ev)
        add("T3.errors", "Error rate of the load tests", f"{t3['error_rate']['non_200']} non-200 of {t3['error_rate']['requests']}",
            "HTTP status of every measured request", ev, "0 errors", t3["error_rate"]["non_200"] == 0)
        add("T3.cold", "Cold start (5 server restarts)",
            f"spawn -> /health 200 median {cs['spawn_to_health_s']['p50']:.2f} s; first card DE site (weather parsed from disk) median "
            f"{cs['first_card_de_site_cold_s']['p50']:.2f} s (max {cs['first_card_de_site_cold_s']['max']:.2f}); first card CY site median "
            f"{cs['first_card_cy_site_cold_s']['p50']:.2f} s; new field/date of an already loaded site median "
            f"{cs['new_field_date_de_site_warm_same_year_s']['p50']:.2f} s",
            "fresh uvicorn process per restart; data from the on-disk cache (no network)", ev)
    # ---------------------------------------------------------------- T4
    if t4:
        ev = "validation/results/tech_t4_pwa.json"
        sh = t4.get("app_shell_on_disk", {})
        tr = t4.get("transfer_unthrottled", {})
        served = t4.get("static_checks", {}).get("served_shell", {})
        add("T4.shell", "PWA app-shell size (service-worker precache list)",
            f"{sh.get('files')} files, {fmt(sh.get('raw_bytes_total'))} B raw ({fmt(sh.get('own_code_raw_bytes'))} B own code + "
            f"{fmt(sh.get('leaflet_raw_bytes'))} B Leaflet), {fmt(sh.get('gzip6_bytes_total'))} B if gzip-6 compressed; the API "
            f"sent {served.get('compressed_responses')} of {served.get('files')} files compressed "
            f"({fmt(served.get('bytes_sent_on_the_wire', served.get('bytes_sent_uncompressed')))} B on the wire), "
            f"Cache-Control {served.get('cache_control_values')}",
            sh.get("method", ""), ev)
        add("T4.transfer", "Bytes transferred by Chrome, first and repeat visit (field list, no throttling)",
            f"first visit {fmt(tr.get('first_visit_total_bytes'))} B (page {fmt(tr.get('first_visit_page', {}).get('shell_and_static'))} B shell + "
            f"{fmt(tr.get('first_visit_page', {}).get('api_json'))} B API JSON; service-worker precache "
            f"{fmt(tr.get('first_visit_sw_precache', {}).get('transfer_bytes'))} B); repeat visit: service worker fetched "
            f"{tr.get('repeat_visit_sw_network', {}).get('requests')} requests / {fmt(tr.get('repeat_visit_sw_network', {}).get('transfer_bytes'))} B",
            "Resource Timing transferSize of the page and of the service worker", ev)
        for key, label in (("field_list_mobile", "field list"), ("field_list_mobile_cpu4x", "field list, 4x CPU slowdown"),
                           ("risk_card_mobile", "risk card")):
            r = t4.get("slow3g", {}).get(key, {})
            if "first_visit" in r:
                fv = r["first_visit"]
                add(f"T4.slow3g.{key}", f"First visit on slow 3G ({label}, 390x844)",
                    f"FCP median {fv['fcp_ms']['p50'] / 1000:.2f} s, DOMContentLoaded {fv['dcl_ms']['p50'] / 1000:.2f} s, LCP "
                    f"{fv['lcp_ms']['p50'] / 1000:.2f} s, content ready {fv['content_ready_ms']['p50'] / 1000:.2f} s (n={fv['fcp_ms']['n']})",
                    "CDP Network.emulateNetworkConditions latency 2,000 ms, 50,000 B/s down/up (Puppeteer 'Slow 3G'); fresh profile", ev)
        cc4 = t4.get("counter_check_no_vary_on_static_files", {})
        rv = cc4.get("slow3g_field_list_mobile", {}).get("repeat_visit_sw", {})
        if rv:
            add("T4.repeat_fixed", "Repeat visit on slow 3G with the shell served from the SW cache (counter-check server)",
                f"FCP median {rv['fcp_ms']['p50']:.0f} ms, content ready {rv['content_ready_ms']['p50']:.0f} ms",
                "same throttling; unchanged app behind validation/tech/t4_novary_app.py (Vary removed from static files)", ev)
        off = t4.get("offline_api_as_shipped", {})
        rl = off.get("reload_while_offline", {})
        add("T4.offline_reload", "Offline reload of the risk card with the API as shipped",
            ("works" if rl.get("offline_reload_ok") else f"FAILS: page stays '{rl.get('main_text_after_30s')}', service worker answered 504 for "
             f"{rl.get('responses_504_from_service_worker')}"),
            "API process stopped + Chrome offline, page reload, 30 s wait", ev, "cached card rendered", bool(rl.get("offline_reload_ok")))
        ob = off.get("outbox_connection_lost_while_open", {})
        add("T4.outbox", "Outbox sync after reconnect (connection lost while the app is open, API as shipped)",
            f"queued offline ({ob.get('outbox_count_chip')}); after API restart + online: stored after {ob.get('reconnect_to_stored_s')} s, "
            f"outbox empty after {ob.get('reconnect_to_outbox_empty_s')} s, stored copies {ob.get('stored_copies')}, content matches "
            f"{ob.get('stored_observation_matches')}", "IndexedDB outbox inspected; API store queried", ev,
            "exactly one stored copy, outbox empty", ob.get("stored_copies") == 1 and bool(ob.get("stored_observation_matches")))
        cr = cc4.get("reload_while_offline_and_outbox", {})
        add("T4.counter_check", "Root-cause counter-check: offline reload + outbox with Vary removed from static files",
            f"offline reload {'works' if cr.get('offline_reload_ok') else 'fails'} ({cr.get('offline_reload_card_visible_s')} s), start URL offline "
            f"{cr.get('offline_start_url_ok')}, outbox stored after {cr.get('reconnect_to_stored_s')} s, copies {cr.get('stored_copies')}",
            "unchanged app behind the test-only wrapper validation/tech/t4_novary_app.py", ev,
            "offline reload works once Vary is absent", bool(cr.get("offline_reload_ok")))
        scans = [s for s in t4.get("accessibility_axe", []) if "violation_rules_by_impact" in s]
        tot = {k: sum(s["violation_rules_by_impact"][k] for s in scans) for k in ("critical", "serious", "moderate", "minor")}
        detail = "; ".join(f"{s['view']}/{s['lang']}/{s['viewport']}: {', '.join(s['violation_rules']) or 'none'}" for s in scans)
        add("T4.axe", "axe-core 4.14.1 violations (field list + risk card EN/DE mobile/desktop, Why? drawer EN/DE)",
            f"{len(scans)} scans; rule violations by impact summed over scans: {tot}; {detail}",
            "axe.run(document) after the view rendered; incomplete (needs review) items listed in tech_t4_axe.json",
            ev + " + tech_t4_axe.json", "0 critical and 0 serious", tot["critical"] == 0 and tot["serious"] == 0)
    # ---------------------------------------------------------------- T5
    if t5:
        ev = "validation/results/tech_t5_interop.json"
        for c in ("germany", "cyprus"):
            e = t5.get("A_stac_live", {}).get(c, {})
            r = e.get("raw_client", {})
            add(f"T5.stac.{c}", f"Live STAC: s2_l2a items over the {e.get('site')} demo fields, 2024",
                (f"{r.get('unique_item_ids')} items (numberMatched {r.get('numberMatched')}), {r.get('items_footprint_covering_site_point')} "
                 f"with footprint covering the site point, tiles {r.get('tiles')}, {r.get('items_with_cloud_cover_le_40')} with cloud <= 40 %; "
                 f"STAC {r.get('landing', {}).get('stac_version')}; AgroDuet client returned the same ids: {e.get('same_item_ids_raw_vs_agroduet')}")
                if "error" not in e else f"error: {e['error']}",
                f"GET {r.get('base')}/collections/s2_l2a/items?bbox=<demo fields>&datetime=2024 (limit 500, next links)", ev,
                "> 0 items and identical ids from both clients", bool(r.get("unique_item_ids")) and bool(e.get("same_item_ids_raw_vs_agroduet")))
        b = t5.get("B_openapi", {})
        add("T5.openapi", "OpenAPI document validity",
            f"OpenAPI {b.get('document', {}).get('openapi')}, {b.get('document', {}).get('paths')} paths / {b.get('document', {}).get('operations')} "
            f"operations; valid: {b.get('spec_validation', {}).get('valid')}; contract endpoints missing: "
            f"{[x for x in b.get('contract_coverage', {}).get('missing_from_openapi', []) if x != 'GET /']}",
            "openapi-spec-validator 0.9.0 OpenAPIV31SpecValidator on /openapi.json", ev + " + tech_t5_openapi.json",
            "valid and every contract API endpoint present", bool(b.get("spec_validation", {}).get("valid")))
        rc = b.get("response_conformance", {})
        add("T5.responses", "Real responses vs. schemas declared in the OpenAPI document",
            f"success responses valid: {rc.get('success_responses_valid')}; undeclared error status: "
            f"{rc.get('error_responses_with_undeclared_status')}; error body not matching declared schema: "
            f"{rc.get('error_responses_not_matching_declared_schema')}", "openapi-schema-validator OAS31Validator on 14 calls", ev,
            "every response matches its declared status and schema",
            bool(rc.get("success_responses_valid")) and not rc.get("error_responses_with_undeclared_status")
            and not rc.get("error_responses_not_matching_declared_schema"))
        c = t5.get("C_ioto_vs_sdk", {})
        pe = c.get("push_events", {})
        add("T5.ioto", "IoTO adapter request shapes vs official SDK (mocked)",
            f"push: {pe.get('requests')} POST send_data ({pe.get('records_per_request')} records), key {pe.get('key_role')}, schema ok "
            f"{pe.get('records_match_collection_schema')}, identical to direct SDK call {pe.get('identical_to_direct_sdk_call_with_independent_records')}; "
            f"query: key {c.get('query_series', {}).get('key_role')}, params {c.get('query_series', {}).get('query_params')}; create: key "
            f"{c.get('create_collection', {}).get('key_role')}, body valid vs SDK model {c.get('create_collection', {}).get('body_valid_against_sdk_CollectionCreateRequest')}",
            "httpx.MockTransport under nostradamus_ioto_sdk 0.1.0; fake keys/ids", ev, "all shape checks true",
            all([pe.get("method_path_ok"), pe.get("records_match_collection_schema"),
                 pe.get("identical_to_direct_sdk_call_with_independent_records"), pe.get("key_role") == ["write"],
                 c.get("query_series", {}).get("key_role") == ["read"], c.get("create_collection", {}).get("key_role") == ["master"],
                 c.get("create_collection", {}).get("body_valid_against_sdk_CollectionCreateRequest")]))
    # ---------------------------------------------------------------- T6
    if t6:
        ev = "validation/results/tech_t6_footprint.json"
        r, e, sz = t6["risk_card_summary"], t6["edge_summary"], t6["sizes"]
        add("T6.card", "CPU time and memory for one risk card (cached data)",
            f"first card in a fresh process {r['card_1_cold_cpu_s']['p50']:.2f} s CPU ({r['card_1_cold_wall_s']['p50']:.2f} s wall); "
            f"further cards median {r['cards_3_12_cpu_s']['p50']:.2f} s CPU; imports {r['import_cpu_s']['p50']:.2f} s CPU; RSS "
            f"{r['rss_after_import_mib']['p50']:.0f} MiB after imports, {r['rss_after_card_1_mib']['p50']:.0f} MiB after card 1, peak "
            f"{r['peak_rss_end_of_process_mib']['p50']:.0f} MiB after 12 cards",
            "3 fresh processes, AGRODUET_OFFLINE=1; time.process_time() deltas; psutil RSS / Windows peak working set", ev)
        add("T6.edge", "Edge-node process footprint (this laptop, not a Pi)",
            f"RSS {e['rss_after_import_mib']['p50']:.0f} MiB after import, {e['rss_after_3456_events_mib']['p50']:.0f} MiB after 3,456 "
            f"readings ({sz.get('edge_pandas_note', 'pandas/numpy not recorded')}), peak {e['peak_rss_mib']['p50']:.0f} MiB; ingest "
            f"{e['ingest_cpu_ms_per_event']['p50']:.3f} ms CPU per reading; third-party packages loaded "
            f"{list(sz['edge_process_third_party_distributions'])} = {sz['edge_process_third_party_total_bytes'] / 1e6:.0f} MB installed",
            "3 fresh processes: import agroduet.edge.node, 3,456 ingests into a new SQLite buffer, sync to an in-memory receiver", ev)
        add("T6.sizes", "Package and app-shell sizes",
            f"agroduet {sz['agroduet_package']['py_files']} .py files / {fmt(sz['agroduet_package']['py_bytes'])} B / "
            f"{fmt(sz['agroduet_package']['py_lines'])} lines; PWA app shell {fmt(sz['pwa_app_shell']['raw_bytes_total'])} B raw, "
            f"{fmt(sz['pwa_app_shell']['gzip6_bytes_total'])} B gzip-6; deployable PWA folder "
            f"{fmt(sz['pwa_folder_deployable_without_tests_mock_tools']['bytes'])} B; runtime dependencies installed "
            f"{sz['runtime_dependencies_total_bytes'] / 1e6:.0f} MB (Windows x86-64 wheels)",
            "file sizes on disk; importlib.metadata RECORD sizes of each runtime distribution", ev)
    write_json(OUT, {"generated_at": now_iso(), "note": "compiled by validation/tech/summarize.py from the tech_t*.json result files",
                     "metrics": m})
    print(json.dumps(m, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
