"""Decide, without a model, what a commit needs: nothing, deterministic findings, and/or a review."""
import ast
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field

from .gitdiff import Commit, FileChange, file_at
from .models import Finding
from .rules import Rules

SYNC_STAMP = "# Last sync:"
# `# reviewer-ok: <check-id> (reason)` on the matched line, or on the added line just above it, tells a check the
# hit is intended (e.g. dropping a retired table). The reason stays in the code for the next reader.
_ACK = re.compile(r"reviewer-ok:\s*([\w-]+(?:\s*,\s*[\w-]+)*)")


@dataclass
class Triage:
    review_files: list[FileChange] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # path -> reason
    findings: list[Finding] = field(default_factory=list)
    needs_agent: bool = False
    reason: str = ""


def triage(repo: str, commit: Commit, rules: Rules) -> Triage:
    t = Triage()
    always = []
    for f in commit.files:
        if f.binary:
            t.skipped[f.path] = "binary"
            continue
        if rules.is_skipped(f.path):
            t.skipped[f.path] = "skip_paths"
            continue
        if _is_synced(repo, commit.sha, f, rules):
            t.skipped[f.path] = "synced copy"
            if _hand_edited_sync_copy(f):
                t.findings.append(Finding(
                    severity="medium", area="sync", file=f.path, line=None, rule="edit the source, not the copy",
                    claim="Synced copy changed without a sync: its '# Last sync:' line didn't change, so the next "
                          "sync will overwrite this edit.",
                    evidence=f"{len(f.added)} added / {len(f.removed)} removed lines, header untouched",
                    source="check",
                ))
            continue
        t.findings.extend(_run_checks(f, rules))
        if syntax := _python_syntax_finding(repo, commit.sha, f):
            t.findings.append(syntax)
        t.review_files.append(f)
        area = rules.area_for(f.path)
        if area and area.always_review:
            always.append(f.path)

    changed = sum(f.changed_lines for f in t.review_files if rules.counts_toward_threshold(f.path))
    if always:
        t.needs_agent, t.reason = True, f"always-review area: {', '.join(always[:3])}"
    elif changed >= rules.review_min_changed_lines:
        t.needs_agent, t.reason = True, f"{changed} changed lines"
    else:
        t.reason = f"small ({changed} changed lines), no always-review area"
    return t


def _is_synced(repo: str, sha: str, f: FileChange, rules: Rules) -> bool:
    if rules.is_synced_path(f.path):
        return True
    if not rules.synced_header or f.deleted:
        return False
    content = file_at(repo, sha, f.path) or ""
    return content.startswith(rules.synced_header)


def _hand_edited_sync_copy(f: FileChange) -> bool:
    body_changed = any(not text.startswith(SYNC_STAMP) for _, text in f.added) or any(
        not text.startswith(SYNC_STAMP) for text in f.removed
    )
    stamp_changed = any(text.startswith(SYNC_STAMP) for _, text in f.added)
    return body_changed and not stamp_changed


def _acked(check_id: str, *texts: str) -> bool:
    for text in texts:
        for m in _ACK.finditer(text):
            if check_id in (x.strip() for x in m.group(1).split(",")):
                return True
    return False


def _run_checks(f: FileChange, rules: Rules) -> list[Finding]:
    out = []
    added = dict(f.added)
    for check in rules.checks:
        if not check.applies_to(f.path):
            continue
        for line_no, text in f.added:
            if check.pattern.search(text) and not _acked(check.id, text, added.get(line_no - 1, "")):
                out.append(Finding(
                    severity=check.severity, area=check.area, file=f.path, line=line_no, rule=check.id,
                    claim=check.message, evidence=text.strip()[:200], source="check",
                ))
                break  # one finding per check per file is enough to look
    return out


def _python_syntax_finding(repo: str, sha: str, f: FileChange) -> Finding | None:
    """Parse a changed .py file as of this commit. Settles syntax questions for certain, so the model is told
    never to guess at them. Medium, not high: CI's Python can be older than the author's, and newer syntax
    would fail here without being a bug."""
    if f.deleted or not f.path.endswith(".py"):
        return None
    content = file_at(repo, sha, f.path)
    if content is None:
        return None
    try:
        ast.parse(content, filename=f.path)
    except SyntaxError as e:
        return Finding(
            severity="medium", area="general", file=f.path, line=e.lineno, rule="python-syntax",
            claim=f"File doesn't parse: {e.msg}.", evidence=(e.text or "").strip()[:200], source="check",
        )
    return None


def gitleaks_findings(repo: str, sha: str, required: bool) -> list[Finding]:
    """Secrets in this commit, values redacted. Runs before anything is sent to the model."""
    if not shutil.which("gitleaks"):
        if required:
            raise RuntimeError("gitleaks is required here but isn't installed")
        return []
    proc = subprocess.run(
        ["gitleaks", "git", repo, "--log-opts", f"-1 {sha}", "--redact", "--no-banner",
         "--report-format", "json", "--report-path", "-", "--exit-code", "0"],
        capture_output=True, text=True,
    )
    try:
        leaks = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"gitleaks output wasn't JSON: {proc.stderr[:300]}") from e
    return [
        Finding(
            severity="high", area="secrets", file=leak.get("File", "?"), line=leak.get("StartLine"),
            rule=f"gitleaks:{leak.get('RuleID', '?')}",
            claim="Possible secret committed. Rotate it if real; removing it from the code is not enough.",
            evidence=leak.get("Match", "")[:120],  # already redacted by --redact
            source="gitleaks",
        )
        for leak in leaks or []
    ]
