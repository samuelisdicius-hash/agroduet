<!-- SPDX-License-Identifier: Apache-2.0 -->
# Security policy

AgroDuet v0.1.0 is a lab prototype (TRL 4). It has not been security-audited and is meant to run on
localhost or in a closed lab network, not on the public internet (see
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)).

## Reporting a vulnerability

Please do **not** describe a security problem in a public issue.

Report it privately through GitHub's **private vulnerability reporting** of this repository: on the
repository page open *Security* > *Advisories* > *Report a vulnerability*. Only the maintainers
(MB Synergius Lab) can read such a report.

GitHub offers private vulnerability reporting only for public repositories, so it cannot be switched on
before this repository is public. The maintainers switch it on immediately after making the repository
public (release order: push to a private repository, make it public, enable private vulnerability
reporting, check that *Report a vulnerability* is shown; item P4 of the validation report). If the
*Report a vulnerability* button is missing, it is not switched on yet: open an issue that only asks the
maintainers for a private security contact, without any details of the problem, and they will reply with
one. If you received the code before its publication, report through the channel you received it from.

Please include the affected version or commit, the component (edge node, API, PWA), steps to reproduce
and the impact you expect. We aim to acknowledge a report within 5 working days; as a micro-SME lab
prototype we cannot promise fix times.

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x (lab prototype) | Security fixes on a best-effort basis |

## Security-relevant configuration

* `AGRODUET_EDGE_TOKEN`: bearer token for the edge uploads and the observation listing. Without it these
  endpoints are closed unless `AGRODUET_EDGE_AUTH=off` is set for local lab use.
* Edge credentials (API token, MQTT user/password) are sent only over TLS or to a loopback host
  (`--mqtt-tls`, `https://` API URL); `AGRODUET_ALLOW_INSECURE_CREDENTIALS=1` is an explicit override.
* Never commit keys, tokens or `.env` files; the NOSTRADAMUS IoT Observatory keys are issued at onboarding.
