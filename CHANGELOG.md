# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Releases are tagged `vX.Y.Z`.

## Unreleased

- First version of the repository standard.
- CodeQL scans workflows and Python by default; projects add others with `"codeql_languages"` and get a warning about code it skips.
- A repo without code, such as prompts only, passes `validate` without choosing checks, and `prompts/` is a standard folder.
- Site kit: longer sections are collapsible and start closed.
- `repo_standard.py apply` requires pull requests on `main` in every repo, also before it has CI.
- Settings standard: mirrors ai-triage-scorer: projects, discussions, forking and branch update suggestions off; merge, squash and rebase allowed.
- Security standard: AI-detected secrets and push protection on; private vulnerability reporting on in public repos.
- A new repo's first CI run warns that setup is needed instead of failing; later runs fail until `init_repo.py` has run.
- Workflow check: refuses `workflow_run` and `issue_comment`, text that outsiders control inside `run:` or `script:`, and unpinned actions in local actions or unusual YAML styles.
- Secret scan: also reads the Git history and finds service accounts, database URIs and JWTs. CI needs `fetch-depth: 0`.
- Red-flag scan: covers `skills/`, renamed imports, dynamic code and commands that are not lists.
- Site check: also checks CSS files, and refuses inline event handlers, page refreshes, SVG data URIs and paths outside the site.
- CodeQL: code from a pull request no longer runs with a token, and a pull request cannot turn its own scan off.
- Workflow check: also refuses `github.ref` and `github.base_ref` in code, escaped or flow-style expressions, and unpinned actions in nested local actions.
- Red-flag scan: also finds `os.exec*` and `os.spawn*`, `asyncio` shells, `runpy`, star imports, computed `getattr` names and risky functions passed on without a call.
- Site check: also refuses inline scripts and styles, `<base>`, `javascript:` links and active content in SVG files. The site kit loads its theme from `theme-init.js`.
- Secret scan: reads the history one file at a time and fails when Git gives an incomplete answer.
- Release packing refuses unsafe names and versions, and the Stop hook reports a missing project folder.
