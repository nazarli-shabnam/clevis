"""Who owns a repository, read from its CODEOWNERS file (#1351)."""

MAX_OWNERS = 5


def parse_owners(text: str) -> list[str]:
    """The repository's owners: those of the catch-all (``*``) rule if there is one (the last such rule wins, as on
    GitHub), otherwise everyone the file names, first mentioned first. Owners are ``@user``, ``@org/team`` or an
    email, at most MAX_OWNERS. Comments and rules without an owner are skipped."""
    catch_all: list[str] = []
    named: list[str] = []
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        owners = [p for p in parts[1:] if p.startswith("@") or "@" in p]
        if not parts or not owners:
            continue
        if parts[0] == "*":
            catch_all = owners
        named += [o for o in owners if o not in named]
    return list(dict.fromkeys(catch_all or named))[:MAX_OWNERS]
