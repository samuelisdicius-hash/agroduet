<!-- SPDX-License-Identifier: Apache-2.0 -->
# Contributing to AgroDuet

AgroDuet is a lab prototype (TRL 4). Issues and pull requests are welcome once the repository is public.
Please keep changes small and include tests.

## Set up and test

Follow the quick start in [README.md](README.md). Before you open a pull request, the suite must pass
offline:

```bash
AGRODUET_OFFLINE=1 .venv/bin/python -m pytest -q          # Linux
$env:AGRODUET_OFFLINE = "1"; .venv\Scripts\python.exe -m pytest -q   # Windows PowerShell
```

* Tests must not need the network. Put fixtures in `tests/fixtures/` together with the script that rebuilt
  them; mark tests that need the internet with `@pytest.mark.network`.
* Add or update tests for every change in behaviour.

## Code conventions

* Every source file starts with an SPDX header: `# SPDX-License-Identifier: Apache-2.0` (Python),
  `// SPDX-License-Identifier: Apache-2.0` (JavaScript), `<!-- SPDX-License-Identifier: Apache-2.0 -->`
  (HTML, Markdown).
* Type hints and docstrings for public functions.
* Endpoints, keys and defaults come from `agroduet/config.py` or environment variables. Never commit keys,
  tokens or `.env` files.
* The shared models (`agroduet/models.py`) and the module contract (`docs/CONTRACT.md`) bind all tiers.
  A change to a model needs matching changes in the API, the PWA and `docs/CONTRACT.md`.
* New text keys go into all four catalogues (`agroduet/i18n/` and `pwa/i18n/`: en, de, lt, el); the tests
  check that the catalogues match.
* PWA: no build step and no CDN at runtime. When a file of the app shell changes, bump `VERSION` in
  `pwa/sw.js`.

## Honesty rules for results

* Never hard-code or invent results, metrics or citations.
* Label every assumption as a heuristic in the docstring and in the card's limitations, for example "heuristic,
  to be calibrated with DLG/ECoE observations".
* Cite literature only after checking the source.
* Validation numbers come from scripts in `validation/` that write evidence files to `validation/results/`;
  documents quote those files.

## Licence of contributions

By submitting a contribution you agree that it is licensed under the Apache License 2.0 (see [LICENSE](LICENSE),
Section 5). Third-party code needs a compatible licence and an entry in [NOTICE](NOTICE).

## Security

Please report security problems privately, not in a public issue: see [SECURITY.md](SECURITY.md)
(GitHub private vulnerability reporting of this repository).
