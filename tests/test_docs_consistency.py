"""Docs-vs-implementation consistency.

These pin the parts of the README that are mechanically checkable
against the code, so documentation drift fails the suite instead of
waiting for someone to read both sides line by line.

Deliberately narrow: only claims with a single source of truth in the
code are asserted. Prose is not checked — it cannot be, and pretending
otherwise would produce brittle tests that punish good writing.
"""

import re
import json
import html
import unicodedata
from urllib.parse import unquote, urlsplit

import pytest


from ccm_constants import STATE_ICONS

REPO = __import__("pathlib").Path(__file__).resolve().parent.parent

#: Section headings per README. The Japanese edition translates them,
#: so every extraction is keyed by language rather than assuming the
#: English wording.
READMES = {
    "README.md": {
        "cli": "### CLI Commands",
        "icons": "Status Icons",
        "claude_md": "Aware of Other Projects",
        "template_heading": "## Multi-Project Environment",
    },
    "README.ja.md": {
        "cli": "### CLIコマンド",
        "icons": "ステータスアイコン",
        "claude_md": "他プロジェクトの存在を教える",
        "template_heading": "## マルチプロジェクト環境",
    },
}

#: Subcommands intentionally absent from the user-facing table:
#: internal plumbing, aliases, and the help/version pair.
UNDOCUMENTED_OK = {
    "reset-window",       # internal post-attach plumbing (bash wrapper)
    "auto-restore",       # run by ccm.tmux (`@ccm-auto-restore`)
    "dock",               # internal: the docked dashboard's key binding and hooks
    "inject-status",      # driven by the status bar, documented separately
    "tree-interactive",   # reached via @ccm-key-tree, not typed by hand
    "dash", "d", "ls", "st", "a", "rm", "reg", "unreg", "mv", "cap",
    "snap", "sl", "ti",   # aliases (documented as a TIP, not rows)
    "help", "version", "--help", "-h", "--version", "-v",
    # Sidekick attention installers: deliberately unlisted while the
    # feature is exploratory. They only do anything for someone
    # running Kimi Code or Grok Build as a sidekick — a tiny audience
    # — and the CLI table is where readers look to learn what ccm can
    # do, so a row naming products most readers do not have costs
    # every reader attention to buy almost none of them anything. The
    # commands work; the guide documents them. Promote to rows when
    # the arrangement is common enough that the row earns its space.
    "setup-sidekick-hooks", "remove-sidekick-hooks",
}


def _dispatcher_commands():
    """Command names the bash dispatcher accepts, from its `case`
    labels — the authoritative list of what `ccm <x>` will run."""
    out = set()
    for line in (REPO / "ccm").read_text().splitlines():
        m = re.match(r"\s{4}([a-z][a-z0-9|_-]*)\)", line)
        if m:
            out.update(m.group(1).split("|"))
    return out


def _section(name, key):
    """Text of a README section, located by that edition's heading.
    Raises rather than returning empty if the heading is gone — a
    silently missing section would make every assertion vacuous."""
    body = (REPO / name).read_text()
    heading = READMES[name][key]
    assert heading in body, f"{name}: heading {heading!r} not found"
    return body.split(heading)[1]


def _readme_commands(name):
    """Command names listed in a README's CLI table."""
    block = _section(name, "cli").split("```")[1]
    return {
        m.group(1)
        for m in (re.match(r"ccm ([a-z-]+)", ln.strip())
                  for ln in block.strip().splitlines())
        if m
    }


class TestCliTable:
    def test_dispatcher_sanity(self):
        """Guard the extraction itself: if the dispatcher's shape
        changes and the regex stops matching, every other assertion
        here would pass vacuously."""
        cmds = _dispatcher_commands()
        assert {"add", "status", "send", "capture"} <= cmds
        assert len(cmds) > 25

    @pytest.mark.parametrize("name", list(READMES))
    def test_every_command_is_documented(self, name):
        docs = _documentation_text(name)
        missing = {cmd for cmd in _dispatcher_commands() - UNDOCUMENTED_OK
                   if not re.search(r"\bccm " + re.escape(cmd) + r"(?![\w-])", docs)}
        assert not missing, (
            f"{name}'s documentation set is missing commands: {sorted(missing)}."
        )

    @pytest.mark.parametrize("name", list(READMES))
    def test_no_phantom_commands(self, name):
        """The costlier direction: a documented command that does not
        exist sends users at something that will just error."""
        phantom = _readme_commands(name) - _dispatcher_commands()
        assert not phantom, f"{name} documents non-existent: {sorted(phantom)}"

    def test_both_languages_list_the_same_commands(self):
        en, ja = (_readme_commands(n) for n in READMES)
        assert en == ja, f"EN-only {sorted(en - ja)}, JA-only {sorted(ja - en)}"


class TestStatusIcons:
    @pytest.mark.parametrize("name", list(READMES))
    def test_every_state_icon_is_documented(self, name):
        """The icons table must cover every state ccm can render —
        an undocumented icon is one the user cannot look up."""
        table = _section(name, "icons").split("###")[0]
        for state, icon in STATE_ICONS.items():
            row = [l for l in table.splitlines()
                   if l.startswith("|") and state in l]
            assert row, f"{name}: no row for state {state}"
            assert icon in row[0], (
                f"{name}: {state} row shows {row[0].strip()!r}, "
                f"but STATE_ICONS says {icon!r}"
            )


class TestClaudeMdTemplate:
    """`ccm setup-claude-md` writes into the user's global Claude Code
    instructions, so the README must not understate what it adds."""

    def _template(self):
        import ccm_claude_md
        return ccm_claude_md.SECTION

    def test_template_still_teaches_send_and_permit_policy(self):
        """If either disappears from the template, the README prose
        describing them becomes wrong in the direction that matters."""
        t = self._template()
        assert "ccm send" in t
        assert "PERMIT" in t and "force" in t

    def _policy_entries(self):
        """{state: text} of the template's state policy list."""
        policy = self._template().split("State policy", 1)[1]
        policy = policy.split("**Handing work back.**", 1)[0]
        entries = re.findall(
            r"- \*\*([A-Z]+)\*\* → (.*?)(?=\n    - |\n\n)", policy, re.S)
        return {state: " ".join(text.split()) for state, text in entries}

    def _guide_defaults(self):
        """{state: the Default cell} of the guide's send table."""
        guide = (REPO / "docs" / "guide.md").read_text(encoding="utf-8")
        table = guide.split("### State policy", 1)[1].split("\n\n", 3)[2]
        rows = [[c.strip() for c in line.strip("|").split("|")]
                for line in table.splitlines()[2:]]
        return {re.match(r"\*\*([A-Z]+)\*\*", r[0]).group(1): r[1]
                for r in rows}

    def test_template_policy_covers_the_guide_s_states(self):
        assert set(self._policy_entries()) == set(self._guide_defaults())

    def test_template_policy_starts_as_the_guide_s_default_does(self):
        """Each entry and each Default cell opens with what `ccm send`
        does without flags: sent, queued or refused. A session that
        reads the template must expect the same, or it sends a queued
        message again."""
        def outcome(text):
            word = re.match(r"\W*(\w+)", text).group(1).lower()
            word = {"send": "sent"}.get(word, word)
            assert word in ("sent", "queued", "refused"), text
            return word
        template, guide = self._policy_entries(), self._guide_defaults()
        assert ({s: outcome(t) for s, t in template.items()}
                == {s: outcome(t) for s, t in guide.items()})

    def test_template_names_the_flag_that_refuses_instead_of_queueing(self):
        t = self._template()
        assert "`--now`" in t
        assert "Queued for" in t and "not delivered" in t

    @pytest.mark.parametrize("name", list(READMES))
    def test_readme_does_not_re_embed_the_template(self, name):
        """No second copy to drift. The section may quote command
        names in prose, but must not reproduce the template's own
        heading — that is what turns into a stale duplicate."""
        section = _section(name, "claude_md").split("###")[0]
        assert READMES[name]["template_heading"] not in section

    @pytest.mark.parametrize("name", list(READMES))
    def test_readme_discloses_the_write_capability(self, name):
        """Whatever the wording, the section must name `ccm send`:
        users decide whether to run setup-claude-md based on it."""
        section = _section(name, "claude_md").split("###")[0]
        assert "ccm send" in section, (
            f"{name}: the setup-claude-md section must disclose that the "
            "template teaches `ccm send`, which writes to other sessions"
        )


def _mentions_flag(text, flag):
    """Whether `text` documents `flag` as a standalone token.

    Substring matching is useless here: `--` occurs inside `--file`,
    `--stdin` and every other long flag, so a naive `in` check reports
    the bare `--` as documented no matter what the text says. That is
    a test passing for the wrong reason — worse than no test, since it
    certifies the one flag most likely to be forgotten."""
    return re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", text) is not None


def _send_flags():
    """Flags `cmd_send`'s argument loop actually accepts, read from
    its comparisons. Mechanical extraction keeps the list honest: a
    flag added to the parser and forgotten in the docs shows up here
    without anyone maintaining a second list."""
    body = (REPO / "lib" / "ccm_send.py").read_text()
    body = body.split("def cmd_send(")[1].split("\n    # State-based gating")[0]
    flags = set()
    for m in re.finditer(r'arg (?:==|in) \(?((?:"[^"]+"(?:,\s*)?)+)\)?', body):
        flags |= set(re.findall(r'"([^"]+)"', m.group(1)))
    return {f for f in flags if f.startswith("-")}


class TestSendFlags:
    """`ccm send`'s flags are the part of the CLI a user is most
    likely to need mid-task and least likely to find by guessing.
    `--` — the only way to send a message beginning with a dash — must
    be in both help outputs, which is precisely where someone whose
    message was just eaten as flags will look."""

    def test_extraction_sanity(self):
        flags = _send_flags()
        assert {"--file", "--stdin", "--force", "--start"} <= flags, flags

    def test_every_flag_appears_in_a_help_output(self):
        """`ccm send --help` and `ccm help` are the two surfaces
        reachable without leaving the terminal."""
        import ccm_send
        helps = ccm_send._SEND_USAGE + "\n" + (REPO / "ccm").read_text()
        missing = sorted(f for f in _send_flags()
                         if not _mentions_flag(helps, f))
        assert not missing, f"flags absent from CLI help: {missing}"

    @pytest.mark.parametrize("name", list(READMES))
    def test_every_flag_is_documented_in_each_language(self, name):
        body = _documentation_text(name)
        missing = sorted(f for f in _send_flags()
                         if not _mentions_flag(body, f))
        assert not missing, f"{name} documentation does not cover: {missing}"


class TestUninstall:
    """Uninstall instructions are audited least and break loudest.
    ccm registers hooks into `~/.claude/settings.json` using absolute
    paths inside the plugin directory, so an uninstall that skips
    `ccm remove-hooks` leaves Claude Code invoking scripts that no
    longer exist on every event — ccm breaking a *different* tool on
    its way out. The `CLAUDE.md` section is the same shape of
    leftover. Both must be undone while ccm is still installed, since
    the commands that undo them ship with it."""

    @pytest.mark.parametrize("name", list(READMES))
    def test_uninstall_detaches_from_claude_code(self, name):
        body = (REPO / name).read_text()
        heading = "## Uninstall" if name.endswith("ja.md") is False else "## アンインストール"
        assert heading in body, f"{name}: uninstall heading not found"
        section = body.split(heading)[1].split("\n## ")[0]
        for cmd in ("ccm remove-hooks", "ccm remove-claude-md"):
            assert cmd in section, f"{name}: uninstall omits `{cmd}`"

    @pytest.mark.parametrize("name", list(READMES))
    def test_detach_comes_before_removing_the_plugin(self, name):
        """Ordering is the whole point: once the plugin directory is
        gone, so are the commands."""
        body = (REPO / name).read_text()
        heading = "## Uninstall" if name.endswith("ja.md") is False else "## アンインストール"
        section = body.split(heading)[1].split("\n## ")[0]
        assert section.index("ccm remove-hooks") < section.index("@plugin"), (
            f"{name}: detaching from Claude Code must precede removing the "
            "plugin from ~/.tmux.conf"
        )


# ─── Options and environment variables ───

#: Knobs that exist for ccm's own plumbing rather than for a user to
#: turn. Each entry says why, because "it is internal" is the excuse
#: that lets a real knob slip through unnoticed.
UNDOCUMENTED_KNOBS_OK = {
    # Runtime signalling between the hooks and the status bar. Written
    # and cleared by ccm within a poll cycle; setting it by hand does
    # nothing lasting.
    "@ccm-permit-pending",
    # Pins state for screenshots and the demo recorder, bypassing
    # detection entirely. Documenting it would advertise a way to make
    # the bar lie.
    "@ccm-mock-state",
    "CCM_MOCK_STATE",
    # Where ccm keeps the status-right-length it replaced, beside
    # `@ccm-orig-status-right`. Written and read by ccm alone.
    "@ccm-orig-sr-length",
    # Path overrides that exist so tests can redirect ccm's runtime
    # files. The user-facing directories (CCM_TMP_DIR, CCM_DATA_DIR)
    # are documented; these are the seams beneath them.
    "CCM_HOOK_DIR",
    # Test seam for the Grok sidekick installer, which otherwise writes
    # into the real ~/.grok.
    "CCM_GROK_HOME",
}


def _lib_sources():
    return sorted((REPO / "lib").glob("*.py"))


def _implemented_tmux_options():
    """Every `@ccm-…` global option the code reads."""
    found = set()
    for path in _lib_sources():
        found |= set(re.findall(r"@ccm-[a-z0-9-]+",
                                path.read_text(encoding="utf-8")))
    return found


def _implemented_env_vars():
    """Every `CCM_…` variable the code reads from the environment.

    Scoped to `os.environ` reads on purpose: that is what makes a name
    a knob someone can set. Names that merely appear in a string or a
    constant are not something a user can turn.
    """
    found = set()
    pattern = re.compile(r"os\.environ(?:\.get)?[\(\[]\"(CCM_[A-Z0-9_]+)\"")
    for path in _lib_sources():
        found |= set(pattern.findall(path.read_text(encoding="utf-8")))
    return found


def _documentation_paths(name):
    suffix = '.ja' if name == 'README.ja.md' else ''
    return (name, f'docs/guide{suffix}.md', f'docs/diagnostics{suffix}.md')


def _documentation_text(name):
    return "\n".join((REPO / path).read_text(encoding="utf-8")
                     for path in _documentation_paths(name))


class TestKnobsAreDocumented:
    """A knob nobody documented is a knob nobody can use.

    Options and environment variables have a single source of truth in
    the code, so the drift is mechanically checkable — unlike prose.
    The guide holds the tuning tables, so every option must appear
    there.
    """

    @pytest.mark.parametrize("name", list(READMES))
    def test_every_tmux_option_appears_in_the_docs(self, name):
        docs = _documentation_text(name)
        missing = sorted(
            opt for opt in _implemented_tmux_options()
            if opt not in UNDOCUMENTED_KNOBS_OK and opt not in docs
        )
        assert not missing, (
            "tmux options read by the code but absent from this language's README/guide/diagnostics: "
            f"{missing}. Document them, or add them to "
            "UNDOCUMENTED_KNOBS_OK with the reason."
        )

    @pytest.mark.parametrize("name", list(READMES))
    def test_every_environment_variable_appears_in_the_docs(self, name):
        docs = _documentation_text(name)
        missing = sorted(
            var for var in _implemented_env_vars()
            if var not in UNDOCUMENTED_KNOBS_OK and var not in docs
        )
        assert not missing, (
            "environment variables read by the code but absent from "
            f"{name}/guide/diagnostics: {missing}. Document them, or add them to "
            "UNDOCUMENTED_KNOBS_OK with the reason."
        )

    def test_the_scan_finds_the_knobs_it_is_meant_to(self):
        """Positive control. Without it, a scan that silently matched
        nothing would pass both checks above and report perfect
        documentation coverage of an empty set."""
        assert "@ccm-status-line" in _implemented_tmux_options()
        assert "CCM_IDLE_EXIT_TIMEOUT" in _implemented_env_vars()

    def test_exemptions_are_still_real(self):
        """An exemption for a knob that no longer exists is stale
        permission to skip something. Fails when one is removed from
        the code but left in the list."""
        known = _implemented_tmux_options() | _implemented_env_vars()
        stale = sorted(k for k in UNDOCUMENTED_KNOBS_OK if k not in known)
        assert not stale, (
            f"UNDOCUMENTED_KNOBS_OK lists knobs the code no longer reads: "
            f"{stale}"
        )


# Local Markdown links are checked without network access. Headings in fenced
# examples are not anchors; explicit HTML anchors and duplicate headings are.
def _outside_fences(text):
    fence = None
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
        elif fence is None:
            yield line


def _heading_slug(heading):
    heading = html.unescape(re.sub(r"<[^>]*>", "", heading)).lower()
    return ''.join(c for c in heading
                   if c in '-_ ' or unicodedata.category(c)[0] in 'LN').replace(' ', '-')


def _anchors(text):
    anchors, counts = set(), {}
    for line in _outside_fences(text):
        anchors.update(re.findall(r'<a\s+(?:id|name)=["\']([^"\']+)', line))
        heading = re.match(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?$", line)
        if heading:
            base = _heading_slug(heading.group(1))
            number = counts.get(base, 0)
            candidate = f'{base}-{number}' if number else base
            while candidate in anchors:
                number += 1
                candidate = f'{base}-{number}'
            counts[base] = number + 1
            anchors.add(candidate)
    return anchors


def _local_links(text):
    for line in _outside_fences(text):
        urls = re.findall(r'!?\[[^\]]*\]\(([^)]+)\)', line)
        reference = re.match(r'^ {0,3}\[[^\]]+\]:\s*(\S+)', line)
        if reference:
            urls.append(reference.group(1))
        urls += re.findall(r'(?:href|src)=["\']([^"\']+)', line)
        for raw in urls:
            raw = raw.strip().split(' "', 1)[0].strip('<>')
            url = urlsplit(raw)
            if not url.scheme and not url.netloc:
                yield unquote(url.path), unquote(url.fragment)


DOC_SOURCES = tuple(dict.fromkeys(path for name in READMES for path in _documentation_paths(name)))


@pytest.mark.parametrize('source', DOC_SOURCES + ('CHANGELOG.md', 'docs/state-machine.md', 'CONTRIBUTING.md'))
def test_local_document_links_and_anchors_exist(source):
    path = REPO / source
    for destination, fragment in _local_links(path.read_text()):
        target = (path.parent / destination).resolve() if destination else path
        assert target.exists(), f'{source}: missing link target {destination}'
        if fragment and target.suffix == '.md':
            assert fragment in _anchors(target.read_text()), f'{source}: missing anchor {destination}#{fragment}'


@pytest.mark.parametrize('name', list(READMES))
def test_original_guide_anchors_remain_reachable(name):
    guide = _documentation_paths(name)[1]
    required = json.loads((REPO / 'tests/fixtures/docs/guide-anchors.json').read_text())[guide]
    assert set(required) <= _anchors((REPO / guide).read_text())


@pytest.mark.parametrize('name', list(READMES))
def test_moved_headings_have_direct_diagnostic_links(name):
    _, guide, diagnostic = _documentation_paths(name)
    text = (REPO / guide).read_text()
    target = (REPO / diagnostic).name
    required = json.loads((REPO / 'tests/fixtures/docs/moved-headings.json').read_text())[guide]
    for heading in required:
        section = text.split(heading + '\n', 1)[1].split('\n#', 1)[0]
        assert f'({target}#{_heading_slug(heading.lstrip("# "))})' in section


@pytest.mark.parametrize('kind', ['guide', 'diagnostics'])
def test_document_structure_matches_between_languages(kind):
    def levels(text):
        return [len(re.match(r'^(#+)', line).group(1)) for line in _outside_fences(text)
                if re.match(r'^#{1,6} ', line)]
    assert levels((REPO / f'docs/{kind}.md').read_text()) == levels((REPO / f'docs/{kind}.ja.md').read_text())


def test_markdown_anchor_parser_ignores_code_and_handles_compatibility_anchors():
    sample = '# A `command` / title\n### A `command` / title\n```md\n## Not an anchor\n```\n<a id="stable"></a>\n## 日本語（例）\n'
    assert _anchors(sample) == {'a-command--title', 'a-command--title-1', 'stable', '日本語例'}
    assert list(_local_links('[Jump](guide.md#there)\n```\n[Example](missing.md)\n```')) == [('guide.md', 'there')]
