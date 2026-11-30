<!-- SPDX-License-Identifier: Apache-2.0 -->
# Superseded evidence: the run before the defect fixes

These files are unchanged copies of evidence files written on 2026-11-30 by the validation run that followed the
fixes of the independent review (Section 8.1 of the validation report) and **preceded the fixes of the defects
D1-D3 and D5-D8** (Section 8). The run's time is recorded inside each file (`generated_at`).

They are kept only because Section 8 of [../../VALIDATION_REPORT.md](../../VALIDATION_REPORT.md) describes each
defect as it was found, with numbers from this run. **The current evidence is in the parent folder**
`validation/results/`; it was regenerated after the fixes.

| File | Produced by | Cited for |
|---|---|---|
| `tech_summary.json` | `validation/tech/summarize.py` | Headline values of T1-T6 before the fixes |
| `tech_t2_edge_resilience.json` | `validation/tech/t2_edge_resilience.py` | D5: time from uplink return to empty buffer |
| `tech_t4_pwa.json`, `tech_t4_axe.json` | `validation/tech/t4_pwa.py` | D1: offline reload failed with the API as shipped; D7: delivery without compression and `Cache-Control`; D8: `landmark-unique` |
| `shipped_offline_reload_risk_card_mobile.png` | `validation/tech/t4_pwa.py` | D1: the page stayed on "Loading..." after the offline reload |
| `tech_t5_interop.json` | `validation/tech/t5_interop.py` | D2: undeclared 404 and the 422 body shape |
| `tech_t6_footprint.json` | `validation/tech/t6_footprint.py` | D6: edge process memory with pandas loaded |
| `science_cyprus_dry_run.json` | `validation/science/cyprus_dry_run.py` | D3: the 15 November cards of ach-wb-01 at Zadoks 92 |
