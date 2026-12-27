"""Who owns a repository, read from its CODEOWNERS file (#1351)."""

MAX_OWNERS = 5


def parse_owners(text: str) -> list[str]:
    """The repository's owners: those of the catch-all (``*`` or ``**``) rule if there is one (the last such rule wins,
    as on GitHub; an ownerless one clears ownership), otherwise everyone the file names, first mentioned first. Owners
    are ``@user``, ``@org/team`` or an email, at most MAX_OWNERS. Comments and non-catch-all rules without an owner are
    skipped."""
    catch_all: list[str] = []
    named: list[str] = []
    has_catch_all = False
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        if not parts:
            continue
        owners = [p for p in parts[1:] if p.startswith("@") or "@" in p]
        if parts[0] in ("*", "**"):
            catch_all = owners
            has_catch_all = True
        if not owners:
            continue
        named += [o for o in owners if o not in named]
    result = catch_all if has_catch_all else named
    return list(dict.fromkeys(result))[:MAX_OWNERS]
