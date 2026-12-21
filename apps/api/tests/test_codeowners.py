"""CODEOWNERS parsing for the repo-owner column (#1351)."""

from src.services.codeowners import MAX_OWNERS, parse_owners


def test_the_catch_all_rules_owners_are_the_repos_owners_and_the_last_one_wins():
    text = "# who reviews\n* @acme/platform\n/docs/ @acme/writers\n*   @acme/security  @carol # default\n"
    assert parse_owners(text) == ["@acme/security", "@carol"]


def test_without_a_catch_all_everyone_named_counts_first_mentioned_first():
    assert parse_owners("/api/ @alice @acme/api\n/web/ @bob @alice\n") == ["@alice", "@acme/api", "@bob"]


def test_emails_count_and_comments_and_ownerless_rules_are_skipped():
    assert parse_owners("# nothing\n/vendor/\n*.md dev@acme.com # docs\n") == ["dev@acme.com"]


def test_an_empty_or_ownerless_file_has_no_owners_and_the_list_is_capped():
    assert parse_owners("") == []
    assert parse_owners("# only a comment\n") == []
    many = "* " + " ".join(f"@u{i}" for i in range(20))
    assert len(parse_owners(many)) == MAX_OWNERS


def test_a_later_ownerless_catch_all_clears_ownership():
    assert parse_owners("* @alice\n*\n") == []
    assert parse_owners("/docs/ @alice\n*\n") == []
    assert parse_owners("* @a\n* @b\n") == ["@b"]
    assert parse_owners("*\n* @b\n") == ["@b"]
