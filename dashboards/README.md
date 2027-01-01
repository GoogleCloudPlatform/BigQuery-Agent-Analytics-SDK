# Self-Hosted Dashboards

Self-hosted observability and analytics dashboards for BigQuery Agent Analytics.

> **Using a coding agent (Antigravity, Claude Code, Codex)?** Symlink (do not copy) [`skills/bqaa-dashboard-setup/`](../skills/bqaa-dashboard-setup/SKILL.md) from a local clone into your agent's skills directory (e.g., `~/.claude/skills/`, `~/.agents/skills/`, or Antigravity's skills folder) — from the clone root: `test -f "$PWD/skills/bqaa-dashboard-setup/SKILL.md" && mkdir -p ~/.claude/skills && ln -sfn "$PWD/skills/bqaa-dashboard-setup" ~/.claude/skills/bqaa-dashboard-setup` (remove any older copied folder first). It gives a guided, read-only-by-default walkthrough covering dashboard selection, prerequisites, `bq-agent-sdk doctor`, `--dry-run` view planning, and verification.

## Available Dashboards

| Dashboard                   | Primary Use Case                                                                            | Documentation                                               |
| :-------------------------- | :------------------------------------------------------------------------------------------ | :---------------------------------------------------------- |
| **Streamlit**               | Interactive Python-native telemetry inspection, latency distributions, token analytics      | [Streamlit Guide](streamlit/README.md)                      |
| **Grafana**                 | Time-series metrics, customizable SQL panels, public demo sharing, one-command local runner | [Grafana Guide](grafana/README.md) · [grafana.com listing](https://grafana.com/grafana/dashboards/26278/) |
| **Looker Studio**           | Published 8-page BigQuery Agent Analytics template and 7-page BigQuery Conversational Analytics template (`--profile bqca`) over the base events table (no typed views required), zero-install, team-wide reporting | [Looker Studio Guide](looker_studio/README.md)              |
| **Power BI**                | Generated PBIP templates for both the 8-page BigQuery Agent Analytics dashboard and the 7-page BigQuery Conversational Analytics dashboard (`--profile bqca`); browser Web Configurator (`.zip` download), Fabric REST, or Git deploy | [Power BI Guide](power_bi/README.md) · [User Manual](power_bi/USER_MANUAL.md) · [Web Configurator](https://googlecloudplatform.github.io/BigQuery-Agent-Analytics-SDK/power-bi/) (or serve `dashboards/power_bi` over local HTTP as the guide shows) |
| **Web (React/Vite)**        | Full-stack React + TypeScript dashboard with Vercel API backend (formerly `dashboard_v2/`)  | [Web App Guide](web/README.md)                              |
| **MCP App (TypeScript)**    | Interactive Langfuse/Arize-style observability dashboard rendered inside MCP hosts via the MCP Apps extension (also serves as a standalone web app) | [MCP App Guide](mcp_app/README.md)                          |
| **Demo Streamlit (Legacy)** | Original standalone demo app and Colab tutorial for raw ADK table logs                      | [Legacy Demo App](legacy_demo/README.md)                    |

For natural-language questions over the same events, see [conversational analytics](conversational_analytics/README.md): a curated view for a data agent, and ten golden questions with SQL, expected results, and a glossary.
