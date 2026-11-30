# SPDX-License-Identifier: Apache-2.0
"""Fast, offline checks of the PWA sources (no browser):

* service-worker precache list is complete and every file exists; app shell < 300 kB (w/o Leaflet)
* SPDX headers; no CDN / external runtime URLs; no EU emblem or EU funding statement
* i18n: identical key sets and placeholders in EN/DE/LT/EL; every key used by the code exists;
  every contract enumeration (diseases, crops, drought classes, ...) is translated
* mock risk cards validate against agroduet.models.RiskCard, are labelled as mock data, are
  internally consistent and are reproducible with pwa/tools/build_mock.py
* WCAG 2.1 AA contrast of the CSS colour tokens (normal and high-contrast theme)
* vendored Leaflet 1.9.4 matches the official SRI hashes and keeps its BSD-2 licence
* the dev server's POST /api/v1/observations is contract-validated and idempotent
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
import typing
import urllib.error
import urllib.request
import uuid
from datetime import date
from pathlib import Path

import pytest
from PIL import Image

from agroduet import config
from agroduet.models import (
    DiseaseId, DroughtClass, DroughtStatus, EconomicAssessment, CropId, Observation, Recommendation,
    RiskCard, RiskLevel, SourceKind,
)

PWA = Path(__file__).resolve().parent.parent
I18N = {code: json.loads((PWA / "i18n" / f"{code}.json").read_text(encoding="utf-8")) for code in ("en", "de", "lt", "el")}
SW_TEXT = (PWA / "sw.js").read_text(encoding="utf-8")
FOOTER = "AgroDuet lab prototype v0.1 (TRL 4) - Synergius Lab - Apache-2.0"
# Official Subresource-Integrity hashes published by Leaflet for 1.9.4 (leafletjs.com download page)
LEAFLET_SRI = {
    "leaflet.js": "sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=",
    "leaflet.css": "sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=",
}
WHEAT = {"septoria_tritici", "yellow_rust", "brown_rust", "powdery_mildew", "fusarium_head_blight"}
BARLEY = {"net_blotch", "powdery_mildew", "brown_rust", "yellow_rust"}
DECISION_BAND_EUR_HA = float(re.search(r"export const DECISION_BAND_EUR_HA = ([\d.]+);",
                                       (PWA / "src" / "economics.js").read_text(encoding="utf-8")).group(1))


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(name, PWA / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _shell() -> list[str]:
    block = re.search(r"const SHELL = \[(.*?)\];", SW_TEXT, re.S).group(1)
    return re.findall(r"'([^']+)'", block)


def _app_text_files() -> list[Path]:
    files = [PWA / "index.html", PWA / "styles.css", PWA / "sw.js", PWA / "manifest.webmanifest"]
    files += sorted((PWA / "src").rglob("*.js"))
    return files


# --------------------------------------------------------------------------- service worker / shell
def test_precache_list_is_complete_and_exists():
    shell = _shell()
    missing = [p for p in shell if not (PWA / p).is_file()]
    assert not missing, f"precached files missing on disk: {missing}"
    expected = {p.relative_to(PWA).as_posix() for p in (PWA / "src").rglob("*.js")}
    expected |= {f"i18n/{c}.json" for c in I18N} | {"index.html", "styles.css", "manifest.webmanifest"}
    expected |= {f"vendor/leaflet/{p.relative_to(PWA / 'vendor' / 'leaflet').as_posix()}"
                 for p in (PWA / "vendor" / "leaflet").rglob("*") if p.suffix in {".js", ".css", ".png"}}
    assert expected <= set(shell), f"not precached: {sorted(expected - set(shell))}"
    assert len(shell) == len(set(shell)), "duplicate precache entries"


def test_service_worker_strategies_present():
    assert re.search(r"const VERSION = '[^']+';", SW_TEXT)
    assert "agroduet-shell-${VERSION}" in SW_TEXT and "agroduet-runtime-${VERSION}" in SW_TEXT
    assert "name.startsWith('agroduet-') && !keep.has(name)" in SW_TEXT   # versioned clean-up
    assert "X-AgroDuet-Fetched-At" in SW_TEXT and "X-AgroDuet-Cache" in SW_TEXT  # staleness exposed
    assert "self.addEventListener('sync'" in SW_TEXT and "FLUSH_OUTBOX" in SW_TEXT
    assert "importScripts('src/outbox-core.js')" in SW_TEXT
    assert "const API_PREFIX = '/api/v1/';" in SW_TEXT
    # D1: app-shell lookups ignore Vary (with "Vary: Origin" on static files the offline start failed)
    assert "const SHELL_MATCH = { ignoreVary: true };" in SW_TEXT
    shell = re.search(r"async function shellStrategy\(req\) \{(.*?)\n\}", SW_TEXT, re.S).group(1)
    nav = re.search(r"async function navigationStrategy\(req\) \{(.*?)\n\}", SW_TEXT, re.S).group(1)
    assert "caches.match(req, SHELL_MATCH)" in shell and "caches.match(INDEX_URL, SHELL_MATCH)" in nav


def test_app_shell_budget_below_300_kb_excluding_leaflet():
    """Everything the browser downloads for the shell (precache + the service worker itself)."""
    sizes = {p: (PWA / p).stat().st_size for p in [*_shell(), "sw.js"] if not p.startswith("vendor/leaflet/")}
    total = sum(sizes.values())
    biggest = sorted(sizes.items(), key=lambda kv: -kv[1])[:5]
    assert total < 300 * 1024, f"app shell {total} bytes; biggest: {biggest}"


def test_no_build_step_and_no_external_runtime_urls():
    allowed = ("https://tile.openstreetmap.org", "https://www.openstreetmap.org/copyright", "http://www.w3.org/2000/svg")
    offenders = []
    for f in _app_text_files():
        for url in re.findall(r"https?://[^\s'\"`)<>]+", f.read_text(encoding="utf-8")):
            if not url.startswith(allowed):
                offenders.append((f.name, url))
    assert not offenders, f"external URLs in the app shell: {offenders}"
    html = (PWA / "index.html").read_text(encoding="utf-8")
    assert '<script type="module" src="src/app.js">' in html
    assert "fonts.googleapis" not in html and "cdn." not in html


def test_spdx_headers():
    checked = []
    for f in sorted(PWA.rglob("*")):
        rel = f.relative_to(PWA).as_posix()
        if not f.is_file() or rel.startswith(("vendor/", "mock/", "i18n/")) or "__pycache__" in rel:
            continue
        if f.suffix not in {".js", ".css", ".py", ".html", ".svg"}:
            continue
        head = "\n".join(f.read_text(encoding="utf-8").splitlines()[:2])
        assert "SPDX-License-Identifier: Apache-2.0" in head, f"missing SPDX header: {rel}"
        checked.append(rel)
    assert len(checked) >= 20


def test_footer_and_no_eu_emblem_or_funding_statement():
    html = (PWA / "index.html").read_text(encoding="utf-8")
    assert FOOTER in html
    assert I18N["en"]["footer.text"] == FOOTER
    pattern = re.compile(r"funded by|co-?funded|european union|eu emblem|eu flag|horizon europe|grant agreement", re.I)
    files = _app_text_files() + sorted((PWA / "i18n").glob("*.json")) + sorted((PWA / "mock").rglob("*.json"))
    hits = [(f.name, m.group(0)) for f in files for m in pattern.finditer(f.read_text(encoding="utf-8"))]
    assert not hits, f"EU funding statement / emblem reference found: {hits}"
    images = [p.name.lower() for p in PWA.rglob("*") if p.suffix.lower() in {".png", ".svg", ".jpg", ".jpeg"}]
    assert not [n for n in images if "eu" in re.split(r"[^a-z]+", n) or "emblem" in n or "flag" in n]


# --------------------------------------------------------------------------------------- manifest
def test_manifest_and_icons():
    manifest = json.loads((PWA / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["name"] == "AgroDuet"
    assert manifest["display"] == "standalone"
    assert not manifest["start_url"].startswith(("http", "/")) and manifest["scope"] == "./"
    by_size = {}
    for icon in manifest["icons"]:
        path = PWA / icon["src"]
        assert path.is_file(), icon
        if icon["type"] == "image/png":
            w, h = (int(x) for x in icon["sizes"].split("x"))
            with Image.open(path) as img:
                assert img.size == (w, h), icon
            by_size.setdefault(icon["sizes"], set()).add(icon.get("purpose", "any"))
    assert "any" in by_size.get("192x192", set()) and "any" in by_size.get("512x512", set())
    assert "maskable" in by_size.get("512x512", set())
    html = (PWA / "index.html").read_text(encoding="utf-8")
    assert f'<meta name="theme-color" content="{manifest["theme_color"]}">' in html


# ------------------------------------------------------------------------------------------- i18n
def test_i18n_same_keys_and_placeholders_in_all_languages():
    en = I18N["en"]
    for code, d in I18N.items():
        assert set(d) == set(en), f"{code}: missing {sorted(set(en) - set(d))}, extra {sorted(set(d) - set(en))}"
        for key, text in d.items():
            assert isinstance(text, str) and text.strip(), f"{code}:{key} empty"
            assert set(re.findall(r"\{(\w+)\}", text)) == set(re.findall(r"\{(\w+)\}", en[key])), f"{code}:{key} placeholders"


def test_i18n_keys_used_by_the_code_exist():
    used = set()
    for f in _app_text_files():
        text = f.read_text(encoding="utf-8")
        used |= set(re.findall(r"\bt\(\s*'([A-Za-z0-9_.-]+)'", text))
        used |= set(re.findall(r'data-i18n="([A-Za-z0-9_.-]+)"', text))
        used |= {m.split(":", 1)[1] for m in re.findall(r'data-i18n-attr="([^"]+)"', text)}
    assert len(used) > 120
    missing = sorted(k for k in used if k not in I18N["en"])
    assert not missing, f"keys used in code but not in en.json: {missing}"


def _literal_values(annotation) -> tuple:
    return typing.get_args(annotation)


def test_contract_enumerations_are_translated():
    keys = set()
    keys |= {f"disease.{d}" for d in _literal_values(DiseaseId)}
    keys |= {f"crop.{c}" for c in _literal_values(CropId)}
    keys |= {f"{p}.{lvl}" for lvl in (*_literal_values(RiskLevel), "none") for p in ("level", "overall")}
    keys |= {f"drought.class.{c}" for c in _literal_values(DroughtClass)}
    keys |= {f"source.{s}" for s in _literal_values(SourceKind)}
    keys |= {f"kind.{k}" for k in _literal_values(Recommendation.model_fields["kind"].annotation)}
    keys |= {f"decision.{d}" for d in _literal_values(EconomicAssessment.model_fields["decision"].annotation)}
    keys |= {f"outlook.{o}" for o in _literal_values(DroughtStatus.model_fields["outlook_7d"].annotation)}
    obs_kind = Observation.model_fields["kind"].annotation
    keys |= {f"obs.{k}" for k in _literal_values(obs_kind)}
    keys |= {f"priority.{p}" for p in (1, 2, 3)}
    keys |= {f"gs.{s}" for s in ("germination", "seedling", "tillering", "stem_elongation", "booting", "heading",
                                 "flowering", "milk_development", "dough_development", "ripening")}
    for code, d in I18N.items():
        missing = sorted(keys - set(d))
        assert not missing, f"{code}: untranslated contract values {missing}"


# ------------------------------------------------------------------------------------- mock data
def _mock_cards() -> dict[str, RiskCard]:
    return {p.stem: RiskCard.model_validate_json(p.read_text(encoding="utf-8"))
            for p in sorted((PWA / "mock" / "riskcards").glob("*.json"))}


def test_mock_riskcards_validate_against_contract_and_are_labelled():
    cards = _mock_cards()
    assert len(cards) >= 2
    for name, c in cards.items():
        assert name == f"{c.field_id}_{c.date.isoformat()}"
        assert c.field_id in config.FIELDS
        assert c.mode == "replay" and c.date < date(2026, 11, 30)
        assert c.growth_stage.date == c.drought.date == c.date
        assert all(d.date == c.date for d in c.diseases)
        assert c.offline_valid_until > c.generated_at
        ids = {s.id for s in c.data_sources}
        for r in c.recommendations:
            assert "limitation.mock_data" in r.explanation.limitations, f"{name}/{r.id} not labelled as mock"
            assert set(r.explanation.data_sources) <= ids, f"{name}/{r.id} unknown data source"
            assert r.explanation.text, "English text pre-rendered for API-like behaviour"
        crop = config.FIELDS[c.field_id].crop
        expected = WHEAT if crop == "winter_wheat" else BARLEY
        assert {d.disease for d in c.diseases} <= expected, f"{name}: disease not relevant for {crop}"
    index = json.loads((PWA / "mock" / "index.json").read_text(encoding="utf-8"))
    assert "NOT model output" in index["_note"]
    listed = {f"{fid}_{d}" for fid, dates in index["riskcards"].items() for d in dates}
    assert listed == set(cards)
    assert index["default_date"] in index["riskcards"]["dlg-ww-01"]


def test_required_demo_examples_present():
    cards = _mock_cards()
    drought = cards["dlg-ww-01_2018-06-20"]
    assert drought.drought.cdi_class == "alert" and drought.overall_level == "high"
    septoria = cards["dlg-ww-01_2024-05-20"]
    sep = next(d for d in septoria.diseases if d.disease == "septoria_tritici")
    assert sep.level == "high"
    top = min(septoria.recommendations, key=lambda r: r.priority)
    assert (top.kind, top.target, top.priority, top.economic.decision) == ("fungicide", "septoria_tritici", 1, "treat")


def test_mock_cards_internally_consistent():
    """Illustrative numbers must still obey the contract semantics (no impossible combinations)."""
    for name, c in _mock_cards().items():
        for d in c.diseases:
            assert abs(sum(x.weight for x in d.drivers) - d.score) <= 0.011, f"{name}/{d.disease} weights"
            expected = "low" if d.score < 0.33 else "moderate" if d.score < 0.66 else "high"
            assert d.level == expected, f"{name}/{d.disease} level"
            assert all(0 <= s <= 1 for s in d.forecast_scores)
        for r in c.recommendations:
            e = r.economic
            if e is None:
                continue
            assert e.avoidable_loss_eur_ha == pytest.approx(e.expected_loss_t_ha * config.FUNGICIDE_EFFICACY * e.price_eur_t, abs=0.01)
            assert e.net_benefit_eur_ha == pytest.approx(e.avoidable_loss_eur_ha - e.treatment_cost_eur_ha, abs=0.01)
            band = DECISION_BAND_EUR_HA
            want = "treat" if e.net_benefit_eur_ha > band else "do_not_treat" if e.net_benefit_eur_ha < -band else "borderline"
            assert e.decision == want, f"{name}/{r.id}"
            assert e.yield_potential_t_ha <= config.FIELDS[c.field_id].expected_yield_t_ha


def test_mock_texts_and_keys_exist_in_all_languages():
    for name, c in _mock_cards().items():
        keys = {c.growth_stage.label_key} | {d.key for d in c.drought.drivers}
        keys |= {d.key for dz in c.diseases for d in dz.drivers}
        for r in c.recommendations:
            e = r.explanation
            keys |= {e.summary_key, *e.limitations} | {d.key for d in e.drivers}
            placeholders = set(re.findall(r"\{(\w+)\}", I18N["en"][e.summary_key]))
            assert placeholders <= set(e.params), f"{name}/{r.id}: params {set(e.params)} vs {placeholders}"
            assert "{" not in (e.text or ""), f"{name}/{r.id}: unrendered text"
        for code, d in I18N.items():
            missing = sorted(keys - set(d))
            assert not missing, f"{name} {code}: {missing}"


def test_decision_band_and_replay_validity_match_the_engine():
    """The PWA's local recalculation and the mock data must use the engine's rules (B5)."""
    build_mock = _load_tool("build_mock")
    assert build_mock.DECISION_BAND_EUR_HA == DECISION_BAND_EUR_HA
    try:
        from agroduet.engine import fusion
    except Exception as exc:  # engine not importable in this checkout
        pytest.skip(f"agroduet.engine.fusion not importable: {exc}")
    assert fusion.DECISION_BAND_EUR_HA == DECISION_BAND_EUR_HA
    assert build_mock.VALID_UNTIL - build_mock.GENERATED_AT == fusion.REPLAY_CARD_VALIDITY
    for value in (-25.0, -10.01, -10.0, 0.0, 9.99, 10.0, 10.01, 40.0):
        want = "treat" if value > DECISION_BAND_EUR_HA else "do_not_treat" if value < -DECISION_BAND_EUR_HA else "borderline"
        assert fusion.decide(value) == want


def test_mock_files_reproducible_from_builder_and_config():
    build_mock = _load_tool("build_mock")
    stale = [p.name for p, text in build_mock.expected_files().items()
             if not p.exists() or p.read_text(encoding="utf-8") != text]
    assert not stale, f"run pwa/tools/build_mock.py: {stale}"
    fc = json.loads((PWA / "mock" / "fields.json").read_text(encoding="utf-8"))
    assert [f["properties"]["id"] for f in fc["features"]] == list(config.FIELDS)
    for f in fc["features"]:
        assert f["geometry"] == config.FIELDS[f["properties"]["id"]].geometry
        assert "geometry" not in f["properties"]


# ----------------------------------------------------------------------------------- WCAG colours
def _tokens(css: str, selector_regex: str) -> dict[str, str]:
    block = re.search(selector_regex + r"\s*\{([^}]*)\}", css).group(1)
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\s*;", block))


def _luminance(hex_color: str) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(a: str, b: str) -> float:
    """WCAG 2.1 contrast ratio of two #rrggbb colours."""
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


TEXT_PAIRS = [
    ("--c-text", "--c-bg"), ("--c-text", "--c-surface"), ("--c-text", "--c-econ-bg"),
    ("--c-muted", "--c-surface"), ("--c-muted", "--c-bg"), ("--c-muted", "--c-econ-bg"),
    ("--c-link", "--c-surface"), ("--c-link", "--c-bg"),
    ("--c-on-brand", "--c-brand"), ("--c-on-brand", "--c-brand-dark"),
    ("--c-brand", "--c-surface"), ("--c-brand-dark", "--c-econ-bg"),
    ("--info-fg", "--info-bg"), ("--warn-fg", "--warn-bg"), ("--err-fg", "--err-bg"),
    ("--replay-fg", "--replay-bg"), ("--nostra-fg", "--nostra-bg"),
    ("--dc-alert-fg", "--c-surface"), ("--dc-normal-fg", "--c-surface"),
] + [(f"--lvl-{lv}-fg", f"--lvl-{lv}-bg") for lv in ("low", "moderate", "high", "none")] \
  + [(f"--dc-{c}-fg", f"--dc-{c}-bg") for c in ("normal", "watch", "warning", "alert", "partial_recovery", "recovery")]
NON_TEXT_PAIRS = [(f"--lvl-{lv}-fill", "--c-track") for lv in ("low", "moderate", "high", "none")] + [
    ("--c-control", "--c-surface"), ("--c-focus", "--c-surface"), ("--c-focus", "--c-bg"),
    ("--c-focus-on-brand", "--c-brand"),
]


@pytest.mark.parametrize("theme", ["default", "high-contrast"])
def test_wcag_aa_contrast_of_colour_tokens(theme):
    css = (PWA / "styles.css").read_text(encoding="utf-8")
    tokens = _tokens(css, r":root")
    text_min = 4.5
    if theme == "high-contrast":
        tokens = {**tokens, **_tokens(css, r"html\.high-contrast")}
        text_min = 7.0                        # high-contrast mode targets WCAG AAA for text
    failures = []
    for fg, bg in TEXT_PAIRS:
        ratio = contrast(tokens[fg], tokens[bg])
        if ratio < text_min:
            failures.append(f"{fg} on {bg}: {ratio:.2f}")
    for fg, bg in NON_TEXT_PAIRS:
        ratio = contrast(tokens[fg], tokens[bg])
        if ratio < 3.0:
            failures.append(f"{fg} vs {bg}: {ratio:.2f} (non-text)")
    assert not failures, failures


def test_contrast_helper_matches_wcag_reference_values():
    assert contrast("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)


# --------------------------------------------------------------------------------- vendored Leaflet
def test_leaflet_vendored_with_licence_and_official_hashes():
    base = PWA / "vendor" / "leaflet"
    assert "Leaflet 1.9.4" in (base / "leaflet.js").read_text(encoding="utf-8")[:200]
    licence = (base / "LICENSE").read_text(encoding="utf-8")
    assert "BSD 2-Clause License" in licence and "Volodymyr Agafonkin" in licence
    for name, sri in LEAFLET_SRI.items():
        digest = base64.b64encode(hashlib.sha256((base / name).read_bytes()).digest()).decode()
        assert f"sha256-{digest}" == sri, name
    for img in ("layers.png", "layers-2x.png", "marker-icon.png", "marker-icon-2x.png", "marker-shadow.png"):
        assert (base / "images" / img).is_file()


# ------------------------------------------------------------------------------------- dev server
def _request(url: str, data: dict | None = None) -> tuple[int, dict, dict]:
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json"}, method="GET" if data is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), json.loads(err.read() or b"null")


def test_dev_server_mock_api_and_idempotent_observations(server):
    base = server.base_url
    assert _request(base + "api/v1/health")[2] == {"status": "ok", "version": "0.1.0"}
    status, headers, fc = _request(base + "api/v1/fields")
    assert status == 200 and fc["type"] == "FeatureCollection" and headers["X-AgroDuet-Data"] == "mock"
    assert _request(base + "api/v1/fields/dlg-ww-01/riskcard?date=2024-05-20&lang=en")[0] == 200
    assert _request(base + "api/v1/fields/dlg-ww-01/riskcard?date=2025-01-01&lang=en")[0] == 404
    obs = {"client_id": str(uuid.uuid4()), "field_id": "dlg-ww-01", "observed_at": "2024-05-20T09:30:00Z",
           "kind": "disease", "disease": "septoria_tritici", "severity": 3, "zadoks": 39}
    assert _request(base + "api/v1/observations", obs)[2] == {"stored": True, "duplicate": False}
    assert _request(base + "api/v1/observations", obs)[2] == {"stored": True, "duplicate": True}
    assert _request(base + "api/v1/observations", {**obs, "client_id": "x2", "severity": 9})[0] == 422
    assert list(server.store.items) == [obs["client_id"]]
    with urllib.request.urlopen(base + "src/app.js", timeout=10) as resp:
        assert resp.headers["Content-Type"].startswith("text/javascript")
        assert resp.headers["Vary"] == "Origin"          # static files: Vary like a CORS server / CDN (D1)
    assert "Vary" not in _request(base + "api/v1/health")[1]
