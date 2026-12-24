# Security Policy

> **Response times:** This is a small open-source project. All response times named in this repository are goals, not commitments.
>
> **Antwortzeiten:** Dies ist ein kleines Open-Source-Projekt. Alle in diesem Repository genannten Antwortzeiten sind Ziele, keine Zusagen.

## Supported Versions

| Version | Supported |
|---------|-----------|
| 1.12.x | Yes |
| < 1.12 | No |

## Reporting a Vulnerability

If you discover a security vulnerability, please **do not** put vulnerability
details into a public GitHub issue. Instead, report it privately:

1. If the [advisory form](https://github.com/open201miles/ticket-master/security/advisories/new) shows a private reporting form, submit the
   report there.
2. Private vulnerability reporting is currently not enabled for this repository.
   If the link shows no form, open a [detail-free security contact request](https://github.com/open201miles/ticket-master/issues/new?title=Security%20contact%20request)
   that contains only the words "Security contact request" - no vulnerability
   details, logs, paths or data. A maintainer will then arrange a private
   channel. There is no monitored security mailbox; please do not report by
   e-mail.

Please include in the private report:
- A description of the vulnerability
- Steps to reproduce or a proof-of-concept
- The potential impact

### Response Targets

These are best-effort maintainer targets, not a contractual guarantee:
- An initial acknowledgement within **48 hours**.
- A preliminary assessment and triage classification within **5 business days**.
- A fix, mitigation plan, or security advisory within **30 days** where feasible.

## Scope & Security Architecture

`ticket-master` is engineered as a local-first task router and AI coding agent triage engine. It enforces strict local boundaries:

- **Zero Network Egress:** `ticket-master` does not make network requests, transmit telemetry, or send user data to remote endpoints.
- **Provider CLI Invocation:** Starters pass bootstrap prompts to locally installed LLM CLIs. Ensure your provider CLI executables are authentic and secured.
- **Configuration Hygiene:** `config/ticket-master.config.json` and real site configurations are gitignored. Do not commit credentials, tokens, or private endpoints.
- **Ticket Privacy:** Runtime ticket files in lifecycle directories (`INBOX`, `ACTIONABLE`, `QUEUED`, `BLOCKED`, `WAITING`, `USER`, `PARKED`, `PENDING`, `SOLVED`) are gitignored by default to prevent leaking internal project context.
- **Unprivileged Execution:** Runs strictly in user mode (`RunAsInvoker`) without administrative elevation.

### Governance & Runtime Invariants

| Invariant | Focus | Enforcement Mechanism |
|---|---|---|
| `INV-LOCAL-01` | Zero Egress | Pure local disk / user cloud sync; zero external telemetry (exception: opt-in `bach_lease`, off by default). |
| `INV-WORKFLOW-02` | Agent Native | Transparent prompt-driven Position 0 triage; no background daemons. |
| `INV-ROUTING-03` | 5D Scoring | 5-dimension deterministic scoring with provider fallback chains. |
| `INV-CLAIM-04` | Multi-System | Atomic filesystem renames (`.claim-<host>-<ts>`); no database locks (exception: opt-in `bach_lease`, off by default). |
| `INV-COMPANION-05` | Companion Pattern | Reusable companion sub-agents for batch orientation savings. |
| `INV-INTAKE-06` | Informal Intake | Byte-identical formalization via `ticket_writer.py --from-file`. |
| `INV-AUDITOR-07` | Auditor Bridge | Fail-closed sparmodus token budget gate for `system-auditor`. |
| `INV-UNPRIV-08` | Non-Elevation | Strict unprivileged `RunAsInvoker` user-mode execution. |
| `INV-PORTABLE-09` | 0 Dependencies | Pure Python standard library (`dependencies = []`). |
| `INV-SLA-10` | 48h target | Best-effort 48-hour response target and multi-OS CI testing matrix. |

---

## Sicherheitsrichtlinie (Deutsch)

### Unterstützte Versionen

| Version | Unterstützt |
|---------|-------------|
| 1.12.x | Ja |
| < 1.12 | Nein |

### Meldung von Sicherheitslücken

Wenn Sie eine Sicherheitslücke entdecken, schreiben Sie bitte **keine** Details dazu in ein öffentliches GitHub-Issue. Melden Sie sie stattdessen vertraulich:

1. Zeigt das [Advisory-Formular](https://github.com/open201miles/ticket-master/security/advisories/new) ein privates Meldeformular, reichen Sie die Meldung dort ein.
2. Private Schwachstellenmeldungen sind für dieses Repository derzeit nicht aktiviert. Zeigt der Link kein Formular, eröffnen Sie eine [detailfreie Kontaktanfrage](https://github.com/open201miles/ticket-master/issues/new?title=Security%20contact%20request), die nur die Worte „Security contact request“ enthält, ohne Schwachstellendetails, Logs, Pfade oder Daten. Ein Maintainer vereinbart dann einen vertraulichen Kanal. Ein überwachtes Sicherheitspostfach gibt es nicht; bitte nicht per E-Mail melden.

Bitte fügen Sie der vertraulichen Meldung Folgendes bei:
- Eine Beschreibung der Schwachstelle
- Schritte zur Reproduktion oder ein Proof-of-Concept
- Eine Einschätzung der potenziellen Auswirkungen

### Reaktionsziele

Dies sind Best-Effort-Ziele der Maintainer, keine vertragliche Zusage:
- **48 Stunden:** Erste Bestätigung des Eingangs der Meldung.
- **5 Werktage:** Vorläufige Sicherheitsbewertung, Schweregrad-Einstufung und Triage.
- **30 Tage:** Bereitstellung eines Patches, Workarounds oder Sicherheitshinweises (wo machbar).

### Sicherheitsarchitektur & Schutzgrenzen

`ticket-master` ist als rein lokales Werkzeug für Aufgabenrouting und Agenten-Triage konzipiert:
- **Kein Netzwerk-Egress:** Das Modul führt standardmäßig keine Netzwerkaufrufe durch und überträgt keinerlei Telemetrie- oder Benutzerdaten.
- **Sichere Subprozesse:** Aufrufe lokaler Provider-CLIs erfolgen mit expliziten Argumenten ohne implizite Shell-Ausführung.
- **Lokale Datenhaltung:** Laufzeit-Tickets und reale Konfigurationsdateien sind per `.gitignore` geschützt und verbleiben ausschließlich auf dem lokalen Rechner.
- **Unprivilegierte Ausführung:** Standardmäßige Ausführung im Benutzermodus (`RunAsInvoker`) ohne administrative Rechte.

#### Governance- & Laufzeit-Invarianten

| Invariante | Bereich | Durchsetzungsmechanismus |
|---|---|---|
| `INV-LOCAL-01` | Zero Egress | Rein lokale Datenhaltung / Nutzer-Cloud-Sync; keine Telemetrie (Ausnahme: Opt-in `bach_lease`, standardmäßig aus). |
| `INV-WORKFLOW-02` | Agent Native | Transparenter, prompt-gesteuerter Position-0-Triage-Modus; keine Daemons. |
| `INV-ROUTING-03` | 5D Scoring | 5-Dimensionen-Scoring mit deterministischer Fallback-Kette. |
| `INV-CLAIM-04` | Multi-System | Atomares Filesystem-Rename (`.claim-<host>-<ts>`); keine DB-Locks (Ausnahme: Opt-in `bach_lease`, standardmäßig aus). |
| `INV-COMPANION-05` | Companion Pattern | Wiederverwendbare Companion-Sub-Agenten zur Orientierungs-Ersparnis. |
| `INV-INTAKE-06` | Formloser Intake | Zeichengetreue Formalisierung via `ticket_writer.py --from-file`. |
| `INV-AUDITOR-07` | Auditor-Brücke | Fail-Closed Token-Sparmodus-Gate für `system-auditor`. |
| `INV-UNPRIV-08` | Keine Elevation | Strikte unprivilegierte `RunAsInvoker`-Benutzermodus-Ausführung. |
| `INV-PORTABLE-09` | 0 Abhängigkeiten | Reine Python-Standardbibliothek (`dependencies = []`). |
| `INV-SLA-10` | 48h-Ziel | 48h-Sicherheits-Reaktionsziel nach bestem Bemühen und Multi-OS-CI-Matrix. |
