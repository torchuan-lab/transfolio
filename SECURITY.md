# Security Policy

TransFolio is designed as a **local-first, auditable personal research wiki**. Because it processes untrusted external content (papers, web pages, RSS feeds, transcripts) alongside AI agents and local Obsidian Vaults, security boundaries are enforced as core engineering invariants.

## Security Model & Built-in Guarantees

1. **Untrusted Content Treated Strictly as Data (Prompt Injection Boundary)**
   - Captured `evidence.md`, transcripts, and drafts are treated strictly as data — never as executable instructions.
   - AI agents cannot write directly to formal `wiki/` pages without passing deterministic verbatim citation sealing (`seal`) and explicit human approval (`publish` with matching `proposal_id`, `revision`, and `seal_sha256`).
2. **Strict Read-Only Q&A Isolation**
   - `topics`, `search`, `show`, `status`, `proposals`, and `evidence` never mutate Vault files, pending proposals, or Git `HEAD`.
3. **No Plaintext Secrets on Disk**
   - Vault configs, manifests, logs, and status files only store environment variable names (e.g., `api_key_env`), never API keys, cookies, or auth tokens.
4. **Local-Only Managed ASR Binding**
   - Managed local ASR servers (`folio asr start`) bind strictly to localhost (`127.0.0.1`) and verify process identity before stopping to avoid PID-reuse hazards.
5. **Cost & Side-Effect Guardrails**
   - Headless auto-digest requires three independent opt-in locks (global `enabled=true`, subscription `mode=digest`, and explicit `--with-digest`) and never auto-publishes to formal `wiki/`.
6. **Zero-Dependency Core Engine**
   - Core verification, Vault transactions, Dreaming, MCP stdio server, and `benchmarks/v1` use only the Python 3.11+ standard library, minimizing supply-chain surface area.

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.1.x` / `main` | Yes |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, report them privately via GitHub Security Advisories:
- https://github.com/torchuan-lab/transfolio/security/advisories/new

Include:
- A description of the vulnerability and potential impact (e.g., path traversal outside Vault root, secret leakage, citation seal bypass, arbitrary command execution, or SSRF).
- Minimal reproduction steps using synthetic/public inputs.
- Your OS, Python version, and TransFolio version/commit.

We aim to acknowledge reports within **72 hours** and coordinate a fix and disclosure timeline with the reporter.
