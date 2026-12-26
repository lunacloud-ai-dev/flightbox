# lunacloud-repo-template

The standard skeleton for lunacloud repositories, plus a tool that checks and applies the parts
GitHub does not copy from a template: settings, rulesets and access.

## Start a new repo

1. On GitHub choose **Use this template** and create the repo. Its first CI run shows a setup
   warning; later runs fail until steps 2 and 3 are done.
2. In a clone of it, on a branch, run:
   `python3 .github/scripts/init_repo.py --repo OWNER/my-tool --description "What it does"`
3. Fill in `README.md`, put the project's tests in `scripts/check.sh`, remove its marker, and merge
   once CI is green. A repo without code, such as prompts only, can leave `scripts/check.sh` as it is.
4. From a clone of this template: `python3 .github/scripts/repo_standard.py apply OWNER/REPO --yes`

## Bring an existing repo in line

`python3 .github/scripts/repo_standard.py audit OWNER/REPO` lists every difference.
The license is MIT unless you pass `--license` and `--license-file`.
Migration order and all the rules: [private_docs/repo-standard.md](private_docs/repo-standard.md).
Why it is this way: [ADR 0001](private_docs/adr/0001-repo-standard.md).
