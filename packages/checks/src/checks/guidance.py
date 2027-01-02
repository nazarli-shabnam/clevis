"""How to fix each check by hand: numbered steps, the docs page, the GitHub role needed, and where in GitHub's
settings to go. ``CheckMetadata`` picks its entry up by check id, the runner puts it on every result, and the UI shows
it in a "How to fix" panel. ``settings_path`` is relative to GitHub's web root; ``{owner}`` and ``{repo}`` are filled in
by the UI (a repo-level check links to the first affected repository)."""
from dataclasses import dataclass

_D = "https://docs.github.com/en/"


@dataclass(frozen=True)
class Guidance:
    steps: tuple[str, ...]
    docs_url: str
    role: str
    scope: str  # "org": one setting for the whole organization; "repo": done in each affected repository
    settings_path: str | None = None


GUIDANCE: dict[str, Guidance] = {
    "organization_members_mfa_required": Guidance(
        ("Open the organization's Settings -> Authentication security.", "Tick \"Require two-factor authentication for everyone in your organization\".", "Save; members without 2FA are removed until they enable it, so warn them first."),
        _D + "organizations/keeping-your-organization-secure/managing-two-factor-authentication-for-your-organization/requiring-two-factor-authentication-in-your-organization",
        "Organization owner", "org", "organizations/{owner}/settings/security",
    ),
    "repository_default_branch_protection_enabled": Guidance(
        ("Open the repository's Settings -> Branches.", "Add a branch protection rule (or ruleset) for the default branch.", "Require a pull request before merging, and save."),
        _D + "repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule",
        "Repository admin", "repo", "{owner}/{repo}/settings/branches",
    ),
    "repository_secret_scanning_enabled": Guidance(
        ("Open the repository's Settings -> Advanced Security (Code security).", "Enable \"Secret scanning\".", "Optionally enable push protection so secrets are blocked before they land."),
        _D + "code-security/secret-scanning/enabling-secret-scanning-features/enabling-secret-scanning-for-your-repository",
        "Repository admin", "repo", "{owner}/{repo}/settings/security_analysis",
    ),
    "repository_dependabot_alerts_enabled": Guidance(
        ("Open the repository's Settings -> Code security.", "Enable \"Dependabot alerts\".", "Turning alerts off also hides this repository from the alerts check, so the score can rise while nothing was fixed."),
        _D + "code-security/dependabot/dependabot-alerts/configuring-dependabot-alerts",
        "Repository admin", "repo", "{owner}/{repo}/settings/security_analysis",
    ),
    "repository_dependabot_alerts_clear": Guidance(
        ("Open the repository's Security -> Dependabot alerts.", "Update the vulnerable dependency (Dependabot can open the pull request) or dismiss the alert with a reason.", "Start with critical and high severity."),
        _D + "code-security/dependabot/dependabot-alerts/viewing-and-updating-dependabot-alerts",
        "Write access", "repo", "{owner}/{repo}/security/dependabot",
    ),
    "repository_code_scanning_alerts_clear": Guidance(
        ("Open the repository's Security -> Code scanning.", "Fix the flagged code, or dismiss the alert with a reason if it is a false positive.", "Re-run the scan to confirm the alert closes."),
        _D + "code-security/code-scanning/managing-code-scanning-alerts/assessing-code-scanning-alerts-for-your-repository",
        "Write access", "repo", "{owner}/{repo}/security/code-scanning",
    ),
    "repository_default_branch_no_force_push": Guidance(
        ("Open the repository's Settings -> Branches and edit the default branch's rule.", "Untick \"Allow force pushes\" (and \"Allow deletions\"), then save."),
        _D + "repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches",
        "Repository admin", "repo", "{owner}/{repo}/settings/branches",
    ),
    "repository_codeowners_present": Guidance(
        ("Create .github/CODEOWNERS in the default branch.", "Add a pattern and owner per line, e.g. \"* @your-org/maintainers\".", "Commit it; reviews are then requested from the owners automatically."),
        _D + "repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners",
        "Write access", "repo", None,
    ),
    "repository_security_policy_present": Guidance(
        ("Open the repository's Security tab and choose \"Set up a security policy\".", "Describe which versions are supported and how to report a vulnerability privately.", "Commit SECURITY.md."),
        _D + "code-security/getting-started/adding-a-security-policy-to-your-repository",
        "Write access", "repo", "{owner}/{repo}/security/policy",
    ),
    "repository_license_present": Guidance(
        ("Add a LICENSE file at the repository root (GitHub's \"Add file\" -> \"Create new file\" offers license templates).", "Pick the license that matches how the code may be used, and commit it."),
        _D + "communities/setting-up-your-project-for-healthy-contributions/adding-a-license-to-a-repository",
        "Write access", "repo", None,
    ),
    "repository_no_stale_branches": Guidance(
        ("Open the repository's Branches -> Stale tab.", "Merge branches that still matter; delete the rest."),
        _D + "pull-requests/collaborating-with-pull-requests/proposing-changes-to-your-work-with-pull-requests/deleting-and-restoring-branches-in-a-pull-request",
        "Write access", "repo", "{owner}/{repo}/branches/stale",
    ),
    "repository_actions_pinned_to_sha": Guidance(
        ("Find each \"uses: owner/action@tag\" line in .github/workflows.", "Replace the tag with the full 40-character commit SHA it points to, keeping the tag as a trailing comment.", "Let Dependabot (package-ecosystem: github-actions) keep the pins current."),
        _D + "actions/security-for-github-actions/security-guides/security-hardening-for-github-actions#using-third-party-actions",
        "Write access", "repo", "{owner}/{repo}/actions",
    ),
    "repository_default_branch_ruleset_required": Guidance(
        ("Open the repository's Settings -> Rules -> Rulesets (or an organization ruleset).", "Create an active ruleset targeting the default branch.", "Require pull request approvals or named status checks, and enforce it."),
        _D + "repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository",
        "Repository admin", "repo", "{owner}/{repo}/settings/rules",
    ),
    "repository_production_environment_protected": Guidance(
        ("Open the repository's Settings -> Environments and choose the production environment.", "Add required reviewers.", "Under deployment branches, limit deployments to protected or selected branches."),
        _D + "actions/managing-workflow-runs-and-deployments/managing-deployments/managing-environments-for-deployment",
        "Repository admin", "repo", "{owner}/{repo}/settings/environments",
    ),
    "organization_members_2fa_enabled": Guidance(
        ("Open the organization's People page and filter by \"2FA: disabled\".", "Ask each listed member to turn on two-factor authentication.", "Then require it for the whole organization so it stays on."),
        _D + "authentication/securing-your-account-with-two-factor-authentication-2fa/configuring-two-factor-authentication",
        "Organization owner", "org", "orgs/{owner}/people",
    ),
    "repository_no_outside_collaborator_admins": Guidance(
        ("Open the organization's Outside collaborators page.", "Lower each admin collaborator's permission on the repository to write or less, or remove them."),
        _D + "organizations/managing-user-access-to-your-organizations-repositories/managing-outside-collaborators/removing-an-outside-collaborator-from-an-organization-repository",
        "Organization owner", "org", "orgs/{owner}/outside-collaborators",
    ),
    "repository_default_branch_requires_review": Guidance(
        ("Open the repository's Settings -> Branches (or Rules -> Rulesets) and edit the default branch's protection.", "Require a pull request before merging and at least one approving review.", "Enforce it for administrators too if they should not bypass it.",),
        _D + "repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#require-pull-request-reviews-before-merging",
        "Repository admin", "repo", "{owner}/{repo}/settings/branches",
    ),
    "repository_secret_scanning_push_protection": Guidance(
        ("Open the repository's Settings -> Advanced Security.", "Turn on Push protection for secret scanning (or enable it for every repository under the organization's Code security settings).", "Developers are then blocked from pushing a detected secret.",),
        _D + "code-security/secret-scanning/enabling-secret-scanning-features/enabling-push-protection-for-your-repository",
        "Repository admin", "repo", "{owner}/{repo}/settings/security_analysis",
    ),
    "organization_workflow_token_read_only": Guidance(
        ("Open the organization's Settings -> Actions -> General.", "Under Workflow permissions choose Read repository contents and packages permissions.", "Let individual workflows request more with an explicit permissions: block.",),
        _D + "actions/security-for-github-actions/security-guides/automatic-token-authentication#modifying-the-permissions-for-the-github_token",
        "Organization owner", "org", "organizations/{owner}/settings/actions",
    ),
}
