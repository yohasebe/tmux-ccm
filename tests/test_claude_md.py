"""The ccm section of the user's CLAUDE.md: reading an installed
section against this ccm's text, adding, replacing and removing it."""
import os
import stat

import pytest

import ccm_claude_md as md

OLDER = md.SECTION.replace("ccm list", "ccm list-all")
USER_TOP = "# Mine\n\nKeep this.\n\n"
USER_END = "\n## After\n\nAnd this.\n"


def _crlf(text):
    return text.replace("\n", "\r\n")


def _file(tmp_path, text):
    path = tmp_path / "CLAUDE.md"
    path.write_bytes(text.encode("utf-8"))
    return str(path)


def _text(path):
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


@pytest.fixture
def answer(monkeypatch):
    """Answer the confirmation; `then` runs while the question waits."""
    def set_answer(reply, then=None):
        def ask(question):
            if then:
                then()
            if reply is None:
                raise EOFError
            return reply
        monkeypatch.setattr("builtins.input", ask)
    return set_answer


class TestSection:
    def test_the_section_is_one_marked_block(self):
        lines = md.SECTION.splitlines()
        assert lines[0] == md.BEGIN
        assert lines[-1] == md.END
        assert md.SECTION.endswith("\n")
        assert md.split(md.SECTION) == ("", md.SECTION, "")


class TestStatus:
    def test_no_file(self, tmp_path):
        assert md.status(str(tmp_path / "CLAUDE.md")) == "absent"

    @pytest.mark.parametrize("text", ["", "# Mine\n\nI use ccm every day.\n"])
    def test_a_file_without_the_markers(self, tmp_path, text):
        assert md.status(_file(tmp_path, text)) == "absent"

    def test_this_ccm_s_section(self, tmp_path):
        path = _file(tmp_path, USER_TOP + md.SECTION + USER_END)
        assert md.status(path) == "current"

    def test_a_section_without_its_final_newline(self, tmp_path):
        path = _file(tmp_path, USER_TOP + md.SECTION.rstrip("\n"))
        assert md.status(path) == "current"

    def test_this_ccm_s_section_with_crlf_endings(self, tmp_path):
        path = _file(tmp_path, _crlf(USER_TOP + md.SECTION + USER_END))
        assert md.status(path) == "current"

    def test_another_text_between_the_markers(self, tmp_path):
        path = _file(tmp_path, USER_TOP + OLDER + USER_END)
        assert md.status(path) == "outdated"

    @pytest.mark.parametrize("text", [
        md.BEGIN + "\ntext\n",                    # no end
        "text\n" + md.END + "\n",                 # no begin
        md.END + "\ntext\n" + md.BEGIN + "\n",    # end first
        md.SECTION + "\n" + md.SECTION,           # two sections
    ])
    def test_markers_that_do_not_enclose_one_section(self, tmp_path, text):
        assert md.status(_file(tmp_path, text)) == "damaged"

    def test_a_marker_inside_a_line_is_not_a_marker(self, tmp_path):
        path = _file(tmp_path, "The line `" + md.BEGIN + "` opens it.\n")
        assert md.status(path) == "absent"

    def test_a_file_that_is_not_text(self, tmp_path):
        path = tmp_path / "CLAUDE.md"
        path.write_bytes(b"\xff")
        assert md.status(str(path)) == "unreadable"


class TestDiff:
    def test_the_difference_is_from_the_installed_text_to_this_one(self):
        lines = md.diff(OLDER)
        changed = [l for l in lines if l[:1] in "+-" and l[:3] not in ("+++", "---")]
        assert len(changed) == 2
        assert changed[0].startswith("-") and "ccm list-all" in changed[0]
        assert changed[1].startswith("+") and "ccm list-all" not in changed[1]

    @pytest.mark.parametrize("same", [md.SECTION, _crlf(md.SECTION),
                                      md.SECTION.rstrip("\n")])
    def test_no_difference_for_this_ccm_s_text(self, same):
        assert md.diff(same) == []


class TestSetupAdds:
    def test_a_new_file_gets_the_section(self, tmp_path, answer, capsys):
        path = str(tmp_path / "CLAUDE.md")
        answer("y")
        assert md.setup(path) == 0
        assert _text(path) == md.SECTION
        out = capsys.readouterr().out
        assert "will be appended" in out and "  ## Multi-Project Environment" in out

    @pytest.mark.parametrize("existing, expected_gap", [
        ("# Mine\n", "\n"), ("# Mine", "\n\n"), ("", "")])
    def test_the_section_follows_the_file_s_text_after_a_blank_line(
            self, tmp_path, answer, existing, expected_gap):
        path = _file(tmp_path, existing)
        answer("yes")
        assert md.setup(path) == 0
        assert _text(path) == existing + expected_gap + md.SECTION

    @pytest.mark.parametrize("reply, code", [("n", 0), ("", 0), (None, 1)])
    def test_nothing_is_written_without_a_yes(self, tmp_path, answer, capsys,
                                             reply, code):
        path = _file(tmp_path, "# Mine\n")
        answer(reply)
        assert md.setup(path) == code
        assert _text(path) == "# Mine\n"
        assert "Cancelled." in capsys.readouterr().out

    def test_text_added_while_the_question_waits_is_kept(self, tmp_path, answer):
        path = _file(tmp_path, "# Mine\n")
        answer("y", then=lambda: _file(tmp_path, "# Mine\n\nNew line.\n"))
        assert md.setup(path) == 0
        assert _text(path) == "# Mine\n\nNew line.\n\n" + md.SECTION

    def test_a_section_added_while_the_question_waits_stops_it(
            self, tmp_path, answer, capsys):
        path = _file(tmp_path, "# Mine\n")
        answer("y", then=lambda: _file(tmp_path, "# Mine\n\n" + md.SECTION))
        assert md.setup(path) == 1
        assert _text(path) == "# Mine\n\n" + md.SECTION
        assert "changed while this waited" in capsys.readouterr().err


class TestSetupReplaces:
    def test_this_ccm_s_section_is_left_alone(self, tmp_path, monkeypatch, capsys):
        path = _file(tmp_path, USER_TOP + md.SECTION + USER_END)
        monkeypatch.setattr("builtins.input", lambda q: pytest.fail("asked"))
        assert md.setup(path) == 0
        assert _text(path) == USER_TOP + md.SECTION + USER_END
        assert "up to date" in capsys.readouterr().out

    def test_only_the_section_changes(self, tmp_path, answer, capsys):
        path = _file(tmp_path, USER_TOP + OLDER + USER_END)
        answer("y")
        assert md.setup(path) == 0
        assert _text(path) == USER_TOP + md.SECTION + USER_END
        out = capsys.readouterr().out
        assert "  -" in out and "ccm list-all" in out
        assert "Keep this" not in out and "And this" not in out

    @pytest.mark.parametrize("reply, code", [("n", 0), (None, 1)])
    def test_nothing_is_written_without_a_yes(self, tmp_path, answer, reply, code):
        path = _file(tmp_path, USER_TOP + OLDER + USER_END)
        answer(reply)
        assert md.setup(path) == code
        assert _text(path) == USER_TOP + OLDER + USER_END

    def test_a_section_edited_while_the_question_waits_is_kept(
            self, tmp_path, answer, capsys):
        edited = USER_TOP + OLDER.replace("ccm list-all", "my own note") + USER_END
        path = _file(tmp_path, USER_TOP + OLDER + USER_END)
        answer("y", then=lambda: _file(tmp_path, edited))
        assert md.setup(path) == 1
        assert _text(path) == edited
        assert "changed while this waited" in capsys.readouterr().err

    def test_a_section_removed_while_the_question_waits_is_not_added(
            self, tmp_path, answer):
        path = _file(tmp_path, USER_TOP + OLDER + USER_END)
        answer("y", then=lambda: _file(tmp_path, USER_TOP + USER_END))
        assert md.setup(path) == 1
        assert _text(path) == USER_TOP + USER_END

    def test_the_section_is_read_again_under_the_directory_s_lock(
            self, tmp_path, answer, monkeypatch):
        """Another ccm command holds the lock when this one asks for
        it, edits the section and lets go: this one reads after that,
        and writes nothing."""
        import fcntl
        home = tmp_path / "home"
        home.mkdir()
        path = _file(home, OLDER)
        edited = OLDER.replace("ccm list-all", "my own note")
        answer("y")
        flock = fcntl.flock
        holder = os.open(home, os.O_RDONLY)
        contended = []

        def wait_for_the_holder(fd, operation):
            assert operation == fcntl.LOCK_EX
            with pytest.raises(BlockingIOError):
                flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            contended.append(fd)
            _file(home, edited)
            flock(holder, fcntl.LOCK_UN)
            flock(fd, operation)

        try:
            flock(holder, fcntl.LOCK_EX)
            monkeypatch.setattr(md.fcntl, "flock", wait_for_the_holder)
            assert md.setup(path) == 1
        finally:
            os.close(holder)
        assert len(contended) == 1
        assert _text(path) == edited

    def test_text_around_it_edited_while_the_question_waits_is_kept(
            self, tmp_path, answer):
        path = _file(tmp_path, USER_TOP + OLDER + USER_END)
        answer("y", then=lambda: _file(tmp_path, "# New top\n\n" + OLDER + USER_END))
        assert md.setup(path) == 0
        assert _text(path) == "# New top\n\n" + md.SECTION + USER_END

    def test_a_crlf_section_stays_crlf(self, tmp_path, answer):
        path = _file(tmp_path, _crlf(USER_TOP + OLDER + USER_END))
        answer("y")
        assert md.setup(path) == 0
        assert _text(path) == _crlf(USER_TOP + md.SECTION + USER_END)

    def test_the_file_keeps_its_mode(self, tmp_path, answer):
        path = _file(tmp_path, OLDER)
        os.chmod(path, 0o640)
        answer("y")
        assert md.setup(path) == 0
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o640

    def test_a_link_keeps_pointing_at_the_rewritten_file(self, tmp_path, answer):
        real = tmp_path / "real.md"
        real.write_text(OLDER, encoding="utf-8")
        link = tmp_path / "CLAUDE.md"
        link.symlink_to(real)
        answer("y")
        assert md.setup(str(link)) == 0
        assert link.is_symlink()
        assert real.read_text(encoding="utf-8") == md.SECTION

    def test_no_other_file_is_left_beside_it(self, tmp_path, answer):
        home = tmp_path / "home"
        home.mkdir()
        answer("y")
        assert md.setup(_file(home, OLDER)) == 0
        assert os.listdir(home) == ["CLAUDE.md"]

    def test_a_write_that_fails_leaves_the_file(self, tmp_path, answer,
                                                monkeypatch, capsys):
        home = tmp_path / "home"
        home.mkdir()
        path = _file(home, OLDER)
        answer("y")

        def fail(src, dst):
            raise OSError("cannot rename")
        monkeypatch.setattr(md.os, "replace", fail)
        assert md.setup(path) == 1
        assert _text(path) == OLDER
        assert os.listdir(home) == ["CLAUDE.md"]
        assert "nothing was written" in capsys.readouterr().err

    @pytest.mark.parametrize("text", [md.BEGIN + "\ntext\n", "\xff"])
    def test_a_file_it_cannot_read_as_one_section_is_left(
            self, tmp_path, monkeypatch, capsys, text):
        path = tmp_path / "CLAUDE.md"
        path.write_bytes(text.encode("latin-1"))
        monkeypatch.setattr("builtins.input", lambda q: pytest.fail("asked"))
        assert md.setup(str(path)) == 1
        assert path.read_bytes() == text.encode("latin-1")
        assert capsys.readouterr().err


class TestRemove:
    def test_the_text_around_the_section_stays(self, tmp_path):
        path = _file(tmp_path, USER_TOP + md.SECTION + USER_END)
        assert md.remove(path) == 0
        assert _text(path) == USER_TOP + USER_END

    def test_blank_lines_left_at_the_end_go_with_it(self, tmp_path):
        path = _file(tmp_path, USER_TOP + md.SECTION)
        assert md.remove(path) == 0
        assert _text(path) == "# Mine\n\nKeep this.\n"

    def test_a_file_that_held_only_the_section_is_left_empty(self, tmp_path):
        path = _file(tmp_path, md.SECTION)
        assert md.remove(path) == 0
        assert os.path.getsize(path) == 0

    def test_a_section_with_another_text_goes_too(self, tmp_path):
        path = _file(tmp_path, USER_TOP + OLDER + USER_END)
        assert md.remove(path) == 0
        assert _text(path) == USER_TOP + USER_END

    def test_damaged_markers_change_nothing(self, tmp_path, capsys):
        text = "mine\n" + md.BEGIN + "\ntext\n"
        path = _file(tmp_path, text)
        assert md.remove(path) == 1
        assert _text(path) == text
        assert "marker" in capsys.readouterr().err

    def test_a_file_without_a_section_is_left(self, tmp_path, capsys):
        path = _file(tmp_path, "mine\n")
        assert md.remove(path) == 0
        assert _text(path) == "mine\n"
        assert "No ccm section" in capsys.readouterr().out

    def test_no_file(self, tmp_path, capsys):
        assert md.remove(str(tmp_path / "CLAUDE.md")) == 0
        assert "No file found" in capsys.readouterr().out
        assert not os.path.exists(tmp_path / "CLAUDE.md")


class TestMain:
    def test_section_prints_the_text(self, capsys):
        assert md.main(["section"]) == 0
        assert capsys.readouterr().out == md.SECTION

    def test_status_prints_one_word(self, tmp_path, capsys):
        assert md.main(["status", _file(tmp_path, OLDER)]) == 0
        assert capsys.readouterr().out == "outdated\n"

    def test_setup_and_remove_return_their_status(self, tmp_path, answer):
        path = _file(tmp_path, md.BEGIN + "\n")
        assert md.main(["setup", path]) == 1
        assert md.main(["remove", path]) == 1

    @pytest.mark.parametrize("argv", [[], ["status"], ["section", "x"], ["other", "x"]])
    def test_other_arguments_are_a_usage_error(self, capsys, argv):
        assert md.main(argv) == 2
        assert "usage" in capsys.readouterr().err
