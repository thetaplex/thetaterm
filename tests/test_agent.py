import io
import json
import shutil
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from thetaterm import agent
from thetaterm.agent import (
    MAX_REFERENCE_CHARS,
    Agent,
    Turn,
    clean,
    entries,
    excerpt,
    keywords,
    outside,
    problem,
    scan_options,
    truncate_output,
    user_shell,
)


def test_keywords_drop_stopwords_and_plurals():
    assert keywords("Show all the files in my home") == ["file", "home"]


def test_clean_strips_model_wrapping():
    assert clean("```bash\n$ ls -la\n```") == "ls -la"
    assert clean("`du -sh .`") == "du -sh ."
    assert clean("\n\nfind . -name '*.py'\nThis finds files") == "find . -name '*.py'"
    assert clean("Command: `wc -l < README.md`") == "wc -l < README.md"
    # granite: prose, then the fenced command, then an explanation
    reply = (
        "To do this, run:\n\n```bash\nkill $(lsof -ti :3000)\n```\n\nExplanation: ..."
    )
    assert clean(reply) == "kill $(lsof -ti :3000)"


def test_user_shell_follows_login_shell_if_it_parses_like_sh(monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    assert user_shell() == "/bin/sh"
    bash = shutil.which("bash") or "/bin/sh"
    for login in ("/usr/bin/fish", "/no/such/zsh", ""):
        monkeypatch.setenv("SHELL", login)
        assert user_shell() == bash
    monkeypatch.delenv("SHELL")
    assert user_shell() == bash


def test_problem_catches_bad_commands():
    assert problem("ls -la | grep 'a|b' && echo ok") is None
    assert problem("FOO=1 sudo ls; (cd /tmp && pwd)") is None
    assert problem("find . ! -exec test -e {} \\; -print && ! false") is None
    assert problem("find . -exec grep -l x {} ';' -print") is None
    assert "not found" in problem("ls | definitely_not_a_command_xyz")
    assert problem("echo 'unterminated") is not None
    assert problem("") == problem("  ") == "empty command"
    assert "null byte" in problem("ls\x00 -l")
    # `$`: the program is only known when it runs; inside `$(...)` it is known
    assert problem("echo $(date) && $PAGER x") is None
    assert "not found" in problem("echo $(definitely_not_a_command_xyz)")


# BSD du's page, cut down: a synopsis, entries, and options named in prose
DU_PAGE = """DU(1)                General Commands Manual                DU(1)

NAME
     du \u2013 display disk usage statistics

SYNOPSIS
     du [--libxo] [-Aclnx] [-H | -L | -P] [-g | -h | -k | -m] [-a | -s | -d depth]
        [-B blocksize] [-I mask] [-t threshold] [file ...]

DESCRIPTION
     -B blocksize
             Calculate block counts in blocksize byte blocks.  This is different
             from the -h, -k, -m, --si and -g options.

     -d depth
             Display an entry for all files and directories depth directories deep.

     -r      Generate messages about directories that cannot be read.

     -v[+|-]val
             Adjust the value.

     -long   A single-dash long option.
"""


def test_scan_options_rejects_what_the_page_does_not_list():
    assert scan_options(DU_PAGE, ["-b", "."]) == ("-b", 0)
    assert scan_options(DU_PAGE, ["-ab", "."])[0] == "-b"
    assert scan_options(DU_PAGE, ["-a", "-b"])[0] == "-b"
    # a flag with an argument consumes the rest of its word, or the next word
    assert scan_options(DU_PAGE, ["-d", "-b", "-x"]) == (None, 3)
    assert scan_options(DU_PAGE, ["-d1", "-b"])[0] == "-b"
    assert scan_options(DU_PAGE, ["-Bb", "x"]) == (None, 1)
    assert scan_options(DU_PAGE, ["-v-1d", "x"]) == (None, 1)


def test_scan_options_accepts_what_the_page_lists():
    # synopsis clusters, entries, and options only named in prose (-r)
    assert scan_options(DU_PAGE, ["-Aclnx", "-sh", "-r", "-k", "."]) == (None, 4)
    # a word spelled out on the page, a count, and long options (unchecked)
    assert scan_options(DU_PAGE, ["-long", "-5", "--si", "--max-depth=1"]) == (None, 4)
    # options stop at the first operand, at -- and at -, as with BSD getopt
    assert scan_options(DU_PAGE, [".", "-b"]) == (None, 0)
    assert scan_options(DU_PAGE, ["--", "-b"]) == (None, 1)
    assert scan_options(DU_PAGE, ["-", "-b"]) == (None, 0)
    # no man page, nothing to check against
    assert scan_options("", ["-b"]) == (None, 1)


def test_problem_rejects_options_the_man_page_lacks(monkeypatch):
    monkeypatch.setattr(agent, "man_page", lambda c: DU_PAGE if c == "du" else "")
    for command in (
        "du -b . | sort -nr",
        "find . -type f -print0 | xargs -0 du -b | sort -nr | head -n 1",
        "find . -type f -exec du -b {} + | sort -nr",
        "find . -type f -exec du -b {} \\; | sort -nr",
        "ls && sudo du -b 2>/dev/null",
    ):
        assert "-b" in (problem(command) or ""), command
    assert problem("find . -type f -exec du -k {} + | sort -nr") is None


def test_problem_checks_finds_tests_against_its_page(monkeypatch):
    page = "SYNOPSIS\n     find [-H] path ... [expression]\nPRIMARIES\n     -type t\n     -mtime n\n     -exec\n"
    monkeypatch.setattr(agent, "man_page", lambda c: page if c == "find" else "")
    assert "-printf" in problem("find . -type f -printf '%s %p'")
    # an -exec command's options are its own, and numbers are arguments
    assert problem("find . -type f -mtime -7 -exec ls -printf {} +") is None


@pytest.mark.skipif(not shutil.which("zsh"), reason="needs zsh")
def test_problem_accepts_functions_autoloaded_by_the_command(monkeypatch):
    monkeypatch.setattr("thetaterm.agent.SHELL", shutil.which("zsh"))
    assert problem("autoload -Uz zmv && zmv '(*).jpeg' '$1.jpg'") is None
    assert "not found" in problem("zmv '(*).jpeg' '$1.jpg'")


def test_outside_flags_commands_leaving_cwd():
    assert outside("find . -name '*.log' 2>/dev/null | sort") is None
    assert outside("sed -i 's/a/b/' notes.txt && ls src/lib") is None
    assert outside("curl https://example.com -o page.html") is None
    assert outside("find / -name '*.log' -delete") is not None
    assert outside("rm -rf ~/logs") is not None
    assert outside("cp x ../y") is not None
    assert outside("tar -cf out.tar --directory=/etc .") is not None
    assert outside('echo "$HOME"') is not None
    assert outside("sudo ls") is not None
    # the review's misses: home or previous directory, other variables, disks,
    # paths glued to a short option
    for command in (
        "cd && rm -rf *",
        "cd; ls",
        "cd - && ls",
        "popd",
        "cp x $OLDPWD",
        "rm -rf $TMPDIR/*",
        'cp x "${XDG_CONFIG_HOME}/y"',
        "dd if=x.iso of=/dev/disk4 bs=4m",
        "tar -xf a.tar -C/tmp",
        "git -C.. status",
    ):
        assert outside(command) is not None, command
    # the command's own variables, quoted awk fields and harmless devices pass
    for command in (
        "cd src && ls",
        'for f in *.txt; do mv "$f" "$f.bak"; done',
        "ls | while read -r name; do echo $name; done",
        "n=3; head -n $n notes.txt",
        "awk '{print $NF}' notes.txt",
        "ps -u $USER",
        "head -c 10 /dev/urandom > key.bin",
    ):
        assert outside(command) is None, command


def test_excerpt_keeps_whole_entries_and_prefers_rare_words():
    head = "\n".join(f"HEAD {i}" for i in range(20))
    common = "\n\n".join(
        f"     -{c}      Treat the file as a file, {'x' * 900}." for c in "abcd"
    )
    page = (
        f"{head}\n\n{common}\n\n"
        "     -r, --recursive\n"
        "             Recursively search subdirectories\n"
        "             listed on the command line.\n"
        "  -q  quiet\n"
        "  -s  silent\n"
    )
    out = excerpt(page, "search files recursively")
    assert "HEAD 19" in out
    assert (
        "Recursively search subdirectories\n             listed on the command line."
        in out
    )
    assert "  -q  quiet" not in out  # option lines split without blank lines
    assert len(out) <= MAX_REFERENCE_CHARS


def test_reference_returns_man_page_excerpt_or_empty(monkeypatch):
    page = "\n\n".join(f"     -{c}  search {'x' * 900}" for c in "abcdef")
    agent.man_page.cache_clear()
    monkeypatch.setattr(
        agent,
        "sh",
        lambda args: SimpleNamespace(stdout=page if args == ["man", "awk"] else ""),
    )
    out = agent.reference("awk", "search")
    assert "-a  search" in out
    assert len(out) <= MAX_REFERENCE_CHARS
    assert agent.reference("no_such_command_xyz", "q") == ""
    agent.man_page.cache_clear()


def test_entries_keep_an_options_indented_paragraphs():
    page = (
        "     -type t\n"
        "             True if the file is of the specified type:\n"
        "\n"
        "             l       symbolic link\n"
        "\n"
        "     -uid uname\n"
        "             True if the file belongs to uname.\n"
        "\n"
        "EXAMPLES\n"
        "\n"
        "     find . -type l\n"
    )
    assert [text.split()[0] for _, text in entries(page)] == [
        "-type",
        "-uid",
        "EXAMPLES",
        "find",
    ]
    assert "symbolic link" in entries(page)[0][1]


def test_ask_drops_reasoning_effort_if_server_rejects_it(monkeypatch):
    sent = []

    def urlopen(request, timeout):
        body = json.loads(request.data)
        sent.append(body)
        if "reasoning_effort" in body:
            raise urllib.error.HTTPError(
                request.full_url, 400, "", {}, io.BytesIO(b"unknown reasoning_effort")
            )
        return io.BytesIO(b'{"choices": [{"message": {"content": "ls"}}]}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    agent = Agent.__new__(Agent)
    agent.model, agent.url, agent.headers = "m", "http://x/chat/completions", {}
    agent.thinking_off = {"reasoning_effort": "none"}
    assert agent.ask("hi") == "ls"
    assert agent.ask("hi") == "ls"  # remembered: no second rejected request
    assert ["reasoning_effort" in body for body in sent] == [True, False, False]


def test_ask_turns_unexpected_replies_into_runtime_errors(monkeypatch):
    agent = Agent.__new__(Agent)
    agent.model, agent.url, agent.headers = "m", "http://x/chat/completions", {}
    agent.thinking, agent.thinking_off = False, {}
    for body in (b"<html>", b'{"error": "overloaded"}', b'{"choices": []}', b"[]"):
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda request, timeout, body=body: io.BytesIO(body),
        )
        with pytest.raises(RuntimeError):
            agent.ask("hi")


def test_base_url_must_be_http_or_https():
    for url in ("file:///etc", "ftp://example.com", "localhost:11434"):
        with pytest.raises(ValueError):
            Agent("m", url)


def test_choose_takes_the_installed_suggestions():
    agent = Agent("m", "http://localhost")
    agent.ask = lambda prompt, max_tokens=None: (
        "1. `ip` - Linux\n2. definitely_not_xyz, ls\n3. cat\n4. ls\n5. echo"
    )
    expected = (["ip"] if shutil.which("ip") else []) + ["ls", "cat", "echo"]
    assert agent.choose("show the IP addresses of this machine") == expected[:2]
    agent.ask = lambda prompt, max_tokens=None: "definitely_not_xyz"
    assert agent.choose("anything") == []


def test_thinking_skips_suggestions_and_man_page():
    agent = Agent("m", "http://localhost", thinking=True)
    prompts = []
    agent.ask = lambda prompt, max_tokens=None: prompts.append(prompt) or "ls -la"
    assert agent.generate("list files") == "ls -la"
    assert len(prompts) == 1 and "<reference>" not in prompts[0]


def test_follow_up_sees_the_earlier_task_and_command():
    agent = Agent("m", "http://localhost")
    chose, prompts = [], []
    agent.choose = lambda task: chose.append(task) or []
    agent.ask = lambda prompt, max_tokens=None: prompts.append(prompt) or "ls -S *.py"
    history = [("list files by size", "ls -S")]
    assert agent.generate("now only the .py ones", history) == "ls -S *.py"
    assert "<history>" in prompts[0] and "Command: ls -S" in prompts[0]
    # the follow-up names no program: tool choice needs the earlier task's words
    assert "list files by size" in chose[0]
    # history comes before the task, so the task stays last
    assert prompts[0].index("<history>") < prompts[0].index("<task>")


def test_no_history_block_on_a_first_request():
    agent = Agent("m", "http://localhost", thinking=True)
    prompts = []
    agent.ask = lambda prompt, max_tokens=None: prompts.append(prompt) or "ls"
    agent.generate("list files")
    assert "<history>" not in prompts[0]


def test_history_includes_exit_code_and_output_and_caps_reply_tokens():
    agent = Agent("m", "http://localhost")
    seen_max_tokens, prompts = [], []
    agent.choose = lambda task: []

    def fake_ask(prompt, max_tokens=None):
        prompts.append(prompt)
        seen_max_tokens.append(max_tokens)
        return "ls -la"

    agent.ask = fake_ask
    history = [
        Turn("check port", "lsof -i :8080", exit_code=0, output="node 1234 user"),
        Turn("bad cmd", "grep -Z foo", exit_code=2, output="grep: invalid option"),
    ]
    assert agent.generate("fix that error", history) == "ls -la"
    assert seen_max_tokens == [1024]
    # earlier turn keeps task + command, omits stale output
    assert "Command: lsof -i :8080" in prompts[0]
    assert "node 1234 user" not in prompts[0]
    # last turn includes exit code and output
    assert '<output exit="2">\ngrep: invalid option\n</output>' in prompts[0]


def test_truncate_output_strips_ansi_and_caps_length():
    raw = "\x1b[31merror\x1b[0m: " + "a" * 2000 + "TAIL"
    out = truncate_output(raw, limit=120)
    assert "\x1b" not in out
    assert out.startswith("error: ")
    assert "... (truncated) ..." in out
    assert out.endswith("TAIL")
