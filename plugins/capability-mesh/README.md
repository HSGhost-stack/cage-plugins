# Capability Mesh

Gives the main chat model the ability to call other models: chat and reasoning,
code agents, image generation and editing, image understanding, speech, music,
video and 3D model generation. It is a set of
capabilities, not a workflow: formats, paths and the number of steps are call
parameters chosen by the main model.

- **Contracts, not vendors.** Each capability has a fixed contract. Vendors are
  adapters in four tiers: protocol-compatible (OpenAI / Anthropic style, any base
  URL), aggregators (fal, Replicate), declarative manifests from a checksummed
  catalog, and code adapters (Codex CLI, Claude CLI).
- **Live vendor schemas.** fal's per-model OpenAPI and Replicate's model schema are
  read live and cached; parameters the kernel does not know pass straight through.
- **Routing groups** mix vendors and credentials (API key, key + base URL,
  subscription login, local model) with order / rotate / least-used /
  soonest-reset modes and failover on quota, errors or an unavailable network exit.
- **Async jobs** save results as files in the project and return a one-line summary.
- **Spend guard** can hold expensive jobs until the user confirms them.
- **Panel**, centred on models: a Models page by capability (preferred and backup
  models, with an "order & switching" area replacing the routing-group dialog), an
  add-model wizard (vendor → connect and test → pick models → done) with presets for
  common vendors, an Accounts page (accounts per vendor in drag order, detected
  command-line tools with install progress, status, spend, balance where the vendor
  reports it, the last automatic switch), Spend and Jobs. Light and dark themes.
- **Secrets**: with the host platform's vault (engines >= 0.2.5) keys stay outside
  the plugin and are injected per request through the chosen exit node; without it
  they go to the OS keyring or a local encrypted file.

Python standard library only. Tests: `python3 -m unittest discover -s tests/capability_mesh`
from the repository root.
