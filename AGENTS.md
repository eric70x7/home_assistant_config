# AGENTS.md — Workflow conventions for AI assistants (and humans)

## Git / branch workflow

- The default and only long-lived branch is **`master`**.
- **Never commit directly to `master`.**
- All new work goes on a feature branch **cut from `master`**, committed there, and submitted as a **pull request back into `master`**.
- There is **no `develop` branch in the workflow**. Do not branch from or merge into `develop` (the branch may exist as a historical artifact — ignore it).
- Pull requests should be merged into `master` only after being verified on the live Home Assistant system where applicable.

## Home Assistant specifics

- Local working copy: `Lumo_Local/home_assistant_config` — prefer it over working on GitHub directly.
- Repo: `git@github.com:eric70x7/home_assistant_config.git`
- Never commit to `master` directly; use the feature-branch + PR flow above.
- Before pushing YAML changes, run `yamllint .` — the CI pipeline enforces it on every PR.
- Dashboard files: the Jones Home, Energy, Outside and Media dashboards are
  YAML-mode (`lovelace-home.yaml`, `lovelace-energy.yaml`,
  `lovelace-outside.yaml`, `lovelace-media.yaml`), each registered via its
  own stanza under `lovelace: dashboards:` in `configuration.yaml`. The
  default Overview dashboard remains storage-mode (UI-managed).
