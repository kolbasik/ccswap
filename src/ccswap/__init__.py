"""Moves Claude Code from your main account to a fallback account's token when the main one reaches
its usage limit, on to the next fallback when that one does, and back after the main reset. It adds or removes one setting, `apiKeyHelper`, in the
user settings; open sessions reload it by themselves. The main login is never read or changed."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

USAGE = """ccswap - use other Claude accounts of yours while the main one is at its limit

  ccswap setup                 choose the main account, add fallbacks, switch it all on
  ccswap status                which account is in use, and until when
  ccswap main                  choose the main account
  ccswap add [name]            add a fallback account, or replace its token
  ccswap remove <name>         remove a fallback account
  ccswap on [name] [HH:MM]     use a fallback now, until that time or until "off"
  ccswap off                   back to the main account
  ccswap check [name]          try the stored tokens with one small request each
  ccswap uninstall             remove everything ccswap added

Fallbacks are used in the order you add them."""

WINDOWS = sys.platform == "win32"
KEYCHAIN_ITEM = "secrets/claude/fallback-token"
SAME = 120  # two reset times this close are the same limit
RETRY = 1800  # a limit without a reset time: try that account again after this long
HIT = re.compile(r"hit your .*limit", re.I)
OURS = re.compile(r'^"[^"]*ccswap(\.exe)?" (helper [a-z0-9-]+|hook)$', re.I)


class Problem(Exception):
    """Something the user can act on; shown without a traceback."""


# ---------------------------------------------------------------- files


def read_json(file, missing):
    if not file.exists():
        return missing
    try:
        return json.loads(file.read_text("utf-8"))
    except ValueError:
        raise Problem(f"{file} is not valid JSON; nothing changed") from None


def write_json(path, value):
    """Through a temp file, so Claude Code never reads half of it; a symlink stays a symlink."""
    file = Path(os.path.realpath(path))
    mode = stat.S_IMODE(file.stat().st_mode) if file.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=f"{file.name}.")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, file)


# ---------------------------------------------------------------- pure helpers


def clock(epoch, now):
    then = datetime.fromtimestamp(epoch)
    return then.strftime("%H:%M" if then.date() == datetime.fromtimestamp(now).date() else "%Y-%m-%d %H:%M")


def parse_until(text, now):
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text)
    if not match:
        raise Problem(f'"{text}" is not a time like 14:30')
    then = datetime.fromtimestamp(now).replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
    return int((then if then.timestamp() > now else then + timedelta(days=1)).timestamp())


def token_problem(token):
    if not token:
        return "no token stored"
    if not re.fullmatch(r"sk-ant-oat\d\d-[\w-]+", token, re.ASCII):
        return "not a `claude setup-token` token (sk-ant-oat…)"
    return None


def reset_in(transcript, message):
    """The reset time Claude Code recorded with this limit message, or None."""
    try:
        with open(transcript, "rb") as file:
            file.seek(max(0, os.fstat(file.fileno()).st_size - 262144))
            lines = file.read().decode("utf-8", "replace").splitlines()
        entry = json.loads(next(line for line in reversed(lines) if '"isApiErrorMessage":true' in line))
        return entry["apiErrorParams"]["rate_limit_info"]["resetsAt"] if entry["message"]["content"][0]["text"] == message else None
    except (OSError, ValueError, LookupError, TypeError, StopIteration):
        return None


# ---------------------------------------------------------------- the switch


class Swap:
    """`store` keeps a token per name (read, save, delete); `account`, `probe`, `notify` reach outside."""

    def __init__(self, config_dir, exe, store, account, probe, notify, now=lambda: int(time.time())):
        self.dir, self.exe, self.store = Path(config_dir) / "ccswap", str(exe).replace("\\", "/"), store
        self.account, self.probe, self.notify, self.now = account, probe, notify, now
        self.settings_file, self.state_file = Path(config_dir) / "settings.json", self.dir / "state.json"

    def settings(self):
        return read_json(self.settings_file, {})

    def state(self):
        return read_json(self.state_file, {})

    def patch(self, **change):
        self.dir.mkdir(parents=True, exist_ok=True)
        write_json(self.state_file, {**self.state(), **change})

    def tell(self, text):
        self.patch(note={"at": self.now(), "text": text})
        self.notify(text)

    def at(self, epoch):
        return clock(epoch, self.now())

    @staticmethod
    def ours(command):
        return isinstance(command, str) and bool(OURS.match(command))

    def is_on(self):
        return self.ours(self.settings().get("apiKeyHelper"))

    def is_hooked(self):
        groups = self.settings().get("hooks", {}).get("StopFailure", [])
        return any(self.ours(hook.get("command")) for group in groups for hook in group.get("hooks", []))

    def without_hook(self, settings):
        groups = []
        for group in settings.get("hooks", {}).get("StopFailure", []):
            kept = [hook for hook in group.get("hooks", []) if not self.ours(hook.get("command"))]
            if kept:
                groups.append({**group, "hooks": kept})
        hooks = {k: v for k, v in settings.get("hooks", {}).items() if k != "StopFailure"}
        if groups:
            hooks["StopFailure"] = groups
        rest = {k: v for k, v in settings.items() if k != "hooks"}
        return {**rest, "hooks": hooks} if hooks else rest

    def policy(self):
        """A company that forces how people sign in does not allow a second credential: respect it."""
        base = Path({"darwin": "/Library/Application Support/ClaudeCode", "win32": r"C:\Program Files\ClaudeCode"}.get(sys.platform, "/etc/claude-code"))
        files = [self.settings_file.parent / "remote-settings.json", base / "managed-settings.json", *sorted(base.glob("managed-settings.d/*.json"))]
        rules = {key for file in files for key in read_json(file, {})}
        return next((rule for rule in ("forceLoginOrgUUID", "forceLoginMethod") if rule in rules), None)

    def fallbacks(self):
        return self.state().get("fallbacks", [])

    def known(self, name):
        if name not in self.fallbacks():
            raise Problem(f'no fallback named "{name}"; there is: {", ".join(self.fallbacks()) or "none, run: ccswap add"}')
        return name

    def limited_until(self, name):
        until = self.state().get("limits", {}).get(name) or 0
        return until if until > self.now() else None

    def next_fallback(self):
        return next((name for name in self.fallbacks() if not self.limited_until(name) and not token_problem(self.store.read(name))), None)

    def on(self, name=None, until=None):
        settings = self.settings()
        name = self.known(name) if name else self.next_fallback()
        if not name:
            raise Problem("no fallback is ready, see: ccswap status" if self.fallbacks() else "there is no fallback, run: ccswap add")
        if problem := token_problem(self.store.read(name)):
            raise Problem(f"{name}: {problem}, run: ccswap add {name}")
        if rule := self.policy():
            raise Problem(f"your company's managed settings set {rule}, which does not allow a second credential")
        if settings.get("apiKeyHelper") and not self.ours(settings["apiKeyHelper"]):
            raise Problem(f"{self.settings_file} already has another apiKeyHelper")
        self.patch(active=name, since=self.now(), until=until)
        # The name is in the command, so moving to another fallback also reaches open sessions.
        write_json(self.settings_file, {**settings, "apiKeyHelper": f'"{self.exe}" helper {name}'})
        return name

    def off(self):
        settings = self.settings()
        if self.ours(settings.get("apiKeyHelper")):
            del settings["apiKeyHelper"]
            write_json(self.settings_file, settings)
        if self.state_file.exists():
            self.patch(active=None, since=None, until=None)

    def install(self):
        settings = self.without_hook(self.settings())
        hooks = settings.get("hooks", {})
        ours = {"matcher": "rate_limit", "hooks": [{"type": "command", "command": f'"{self.exe}" hook'}]}
        write_json(self.settings_file, {**settings, "hooks": {**hooks, "StopFailure": [*hooks.get("StopFailure", []), ours]}})

    def uninstall(self):
        self.off()
        if self.is_hooked():
            write_json(self.settings_file, self.without_hook(self.settings()))
        for name in self.fallbacks():
            self.store.delete(name)
        shutil.rmtree(self.dir, ignore_errors=True)

    def helper(self, name):
        """Claude Code runs this every 5 minutes while a fallback is on, so the first run after the
        main reset switches back. It still prints the token: the request that asked for it needs one."""
        until = self.state().get("until")
        if until and self.now() >= until and self.is_on():
            self.off()
            self.tell("Back on the main account: its limit has reset.")
        token = self.store.read(name)
        if problem := token_problem(token):
            raise Problem(f"{name}: {problem}")
        return token

    def limits_text(self, main_until):
        parts = [f"main resets {self.at(main_until)}"] if main_until else []
        parts += [f"{name} {self.at(self.limited_until(name))}" for name in self.fallbacks() if self.limited_until(name)]
        return ", ".join(parts)

    def hook(self, payload):
        """Runs when a turn ends in an API error. A session on the main login reports its limit as
        "You've hit your … limit"; one on a token only says "Request rejected (429)"."""
        message = payload.get("last_assistant_message") or ""
        if payload.get("error") != "rate_limit":
            return "not a limit"
        if self.is_on():
            return "the main account, already switched" if HIT.search(message) else self.fallback_refused(payload.get("model"))
        if not HIT.search(message):
            return "not a usage limit"
        state = self.state()
        main, resets_at = state.get("main"), reset_in(payload.get("transcript_path"), message) or self.now() + RETRY
        current = self.account()
        if self.is_on():
            return "another session has just switched"
        if main and (not current or current["id"] != main["id"]):
            self.tell(f"{current['label'] if current else 'This account'} is at its limit, but your main account is {main['label']}: no switch. Run ccswap main to change it.")
            return "not the main account"
        if self.fallbacks() and all(self.limited_until(name) for name in self.fallbacks()):
            self.tell(f"Every account is at its limit: {self.limits_text(resets_at)}.")
            return "every account at its limit"
        try:
            name = self.on(until=resets_at)
        except Problem as problem:
            self.tell(f"The main account is at its limit, no switch: {problem}.")
            return f"no switch: {problem}"
        self.tell(f"The main account is at its limit. On {name} until {self.at(resets_at)}: press Esc, then type continue.")
        return f"switched to {name}"

    def fallback_refused(self, model):
        """The refusal can be a passing one, or come from a session still on the previous fallback:
        only a fresh request on the active token tells, and gives the reset time."""
        state = self.state()
        until, active = state.get("until"), state["active"]
        try:
            limit = self.probe(self.store.read(active), model)
        except Problem:
            limit = {"resets_at": None}
        if not limit:
            return f"{active} still works"
        resets_at = limit["resets_at"] or self.now() + RETRY
        self.patch(limits={**state.get("limits", {}), active: resets_at})
        hint = f" {active} has the same reset time as the main account: its token probably belongs to it." if until and abs(resets_at - until) <= SAME else ""
        if not self.next_fallback():
            text = self.limits_text(until)
            self.off()
            self.tell(f"Every account is at its limit: {text}.{hint}")
            return "every account at its limit, switched back"
        name = self.on(until=until)
        self.tell(f"{active} is at its limit too. Now on {name}: type continue.{hint}")
        return f"switched to {name}"

    def status(self):
        state, on = self.state(), self.is_on()
        main, until, note = state.get("main"), state.get("until"), state.get("note")
        in_use = "main account" if not on else f"{state.get('active')}, until {self.at(until) if until else 'you run: ccswap off'}"
        lines = [f"In use:    {in_use}", f"Main:      {main['label'] if main else 'not chosen, run: ccswap main'}"]
        current = None if on else self.account()
        if main and not on and (not current or current["id"] != main["id"]):
            lines.append(f"           but Claude Code is signed in to {current['label'] if current else 'no account'}: run ccswap main")
        for number, name in enumerate(self.fallbacks(), 1):
            limited = self.limited_until(name)
            lines.append(f"{'Fallbacks:' if number == 1 else '':10} {number}. {name}, {token_problem(self.store.read(name)) or (f'at its limit until {self.at(limited)}' if limited else 'ready')}")
        if not self.fallbacks():
            lines.append("Fallbacks: none, run: ccswap add")
        lines.append(f"Automatic: {'yes' if self.is_hooked() else 'no, run: ccswap setup'}")
        if rule := self.policy():
            lines.append(f"Blocked:   your company's managed settings set {rule}")
        if note:
            lines.append(f"Last:      {self.at(note['at'])} {note['text']}")
        return "\n".join(lines)

    def check(self, name=None):
        names, lines, failed = [self.known(name)] if name else self.fallbacks(), [], False
        if not names:
            raise Problem("there is no fallback, run: ccswap add")
        for name in names:
            token = self.store.read(name)
            try:
                if problem := token_problem(token):
                    raise Problem(problem)
                lines.append(f"{name}: {self.note_limit(name, self.probe(token))}")
            except Problem as problem:
                failed = True
                lines.append(f"{name}: {problem}")
        if failed:
            raise Problem("\n".join(lines))
        return "\n".join(lines)

    def note_limit(self, name, limit):
        limits = {k: v for k, v in self.state().get("limits", {}).items() if k != name}
        if limit:
            limits[name] = limit["resets_at"] or self.now() + RETRY
        self.patch(limits=limits)
        return f"works, at its limit until {self.at(limits[name])}" if limit else "works"

    def add(self, name, typed):
        """Tried before it is saved, so a rejected token never replaces a working one."""
        token = re.sub(r"\s+", "", typed)
        if problem := token_problem(token):
            raise Problem(f"{problem}; nothing stored" if token else "nothing pasted; nothing stored")
        if twin := next((other for other in self.fallbacks() if other != name and self.store.read(other) == token), None):
            raise Problem(f"this token is already stored as {twin}; nothing stored")
        try:
            limit = self.probe(token)
        except Problem as problem:
            raise Problem(f"{problem}\nNothing stored.") from None
        self.store.save(name, token)
        if self.store.read(name) != token:
            raise Problem("the token could not be saved")
        self.patch(fallbacks=[*self.fallbacks(), *([] if name in self.fallbacks() else [name])])
        return f"{name}: stored, {self.note_limit(name, limit)}."

    def remove(self, name):
        self.known(name)
        if self.is_on() and self.state().get("active") == name:
            self.off()
        self.store.delete(name)
        self.patch(fallbacks=[other for other in self.fallbacks() if other != name])
        return self.status()


# ---------------------------------------------------------------- Claude Code, the token store, the desktop


def claude(*args, **options):
    exe = shutil.which("claude")
    if not exe:
        raise Problem("`claude` is not on the PATH; install Claude Code first")
    return subprocess.run([exe, *args], **options)


def signed_in_account():
    """The account Claude Code is signed in to; None on any other credential."""
    try:
        out = claude("auth", "status", capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=20).stdout
        a = json.loads(out)
    except (Problem, OSError, ValueError, subprocess.SubprocessError):
        return None
    if a.get("authMethod") != "claude.ai" or not a.get("email"):
        return None
    plan = ", ".join(part for part in (a.get("orgName"), a.get("subscriptionType")) if part)
    return {"id": f"{a.get('orgId')} {a['email']}", "label": f"{a['email']} ({plan})"}


def probe(token, model=None):
    """One small request through Claude Code itself, in a throwaway config folder without a login.
    None when the token works, its reset time when it is at its limit; a rejected one is a Problem."""
    with tempfile.TemporaryDirectory(prefix="ccswap-probe-", ignore_cleanup_errors=True) as folder:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC", "CLAUDE"))}
        env |= {"CLAUDE_CODE_OAUTH_TOKEN": token, "CLAUDE_CONFIG_DIR": folder, "CLAUDE_CODE_MAX_RETRIES": "1"}
        if base := os.environ.get("CCSWAP_TEST_BASE_URL"):
            env["ANTHROPIC_BASE_URL"] = base
        try:
            r = claude("-p", "--model", model or "haiku", "Hi", cwd=folder, env=env, capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
        except subprocess.TimeoutExpired:
            raise Problem("Claude Code did not answer within 60 seconds") from None
        if r.returncode == 0:
            return None
        said = r.stdout.strip()
        if HIT.search(said):
            return {"resets_at": next(filter(None, (reset_in(file, said) for file in Path(folder).glob("projects/**/*.jsonl"))), None)}
        raise Problem(f"Claude Code could not use the token: {(said or r.stderr.strip()).replace(token, '[token]')[:400]}")


class Keychain:
    """The macOS login keychain."""

    @staticmethod
    def run(*args, **options):
        return subprocess.run(["/usr/bin/security", *args], capture_output=True, text=True, **options)

    def read(self, name):
        r = self.run("find-generic-password", "-s", KEYCHAIN_ITEM, "-a", name, "-w")
        if r.returncode == 36:
            raise Problem("the keychain is locked in this session")
        return r.stdout.strip() if r.returncode == 0 else ""

    def save(self, name, token):
        # `security -i` takes the command on stdin, which keeps the token off the process list. It
        # exits 0 whatever happened: Swap.add reads the token back.
        self.run("-i", input=f"add-generic-password -U -a {name} -s {KEYCHAIN_ITEM} -w {token}\n")

    def delete(self, name):
        self.run("delete-generic-password", "-s", KEYCHAIN_ITEM, "-a", name)


class TokenFiles:
    """Files only the user can read, as Claude Code keeps its own login on Linux and Windows."""

    def __init__(self, folder):
        self.folder = Path(folder)

    def read(self, name):
        file = self.folder / name
        return file.read_text("utf-8").strip() if file.exists() else ""

    def save(self, name, token):
        self.folder.mkdir(parents=True, exist_ok=True)
        self.delete(name)
        with os.fdopen(os.open(self.folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write(token)

    def delete(self, name):
        (self.folder / name).unlink(missing_ok=True)


def notify(text):
    command = None
    if sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-e", "on run a", "-e", 'display notification (item 1 of a) with title "ccswap"', "-e", "end run", text]
    elif shutil.which("notify-send"):
        command = ["notify-send", "ccswap", text]
    if command and "CCSWAP_TEST_TOKENS" not in os.environ:
        try:
            subprocess.run(command, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass  # the switch matters, not the banner


# ---------------------------------------------------------------- the terminal


def need_terminal():
    """A pipe or Claude Code's `!` would leave the token in a transcript."""
    if not sys.stdin.isatty():
        raise Problem("run this in your own terminal, not through Claude Code or a pipe")


def yes(question, by_default=True):
    answer = input(f"{question} {'[Y/n]' if by_default else '[y/N]'} ").strip().lower()
    return answer.startswith("y") if answer else by_default


def read_hidden(question):
    """Unlike getpass, a line break inside the paste belongs to a wrapped token; only one at its end is Enter."""
    print(question, end="", file=sys.stderr, flush=True)
    typed = ""
    try:
        if WINDOWS:
            import msvcrt
            while not typed.endswith("\r") or msvcrt.kbhit():
                typed += msvcrt.getwch()
                if typed.endswith("\x03"):
                    raise KeyboardInterrupt
        else:
            import termios
            import tty
            fd = sys.stdin.fileno()
            before = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)  # Ctrl+C still cancels
                while not typed.endswith(("\r", "\n")):
                    chunk = os.read(fd, 4096).decode("utf-8", "replace")
                    typed = typed[:-1] if chunk == "\x7f" else typed + chunk
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, before)
    finally:
        print(file=sys.stderr)
    return typed


def choose_main(swap):
    swap.off()  # the fallback hides who is signed in
    while True:
        current = swap.account()
        if current and yes(f"Claude Code is signed in to {current['label']}. Use it as your main account?"):
            swap.patch(main=current)
            return f"Main account: {current['label']}"
        if not yes("Sign in to another account now? It becomes the one Claude Code uses."):
            raise Problem("no main account chosen; nothing changed")
        if claude("auth", "login").returncode:
            raise Problem("the sign-in did not finish")


def add(swap, name=None):
    name = (name or input("Name for this fallback account, such as personal: ")).strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise Problem("a name has only letters, digits and hyphens")
    stored = swap.store.read(name)
    if stored and yes(f"A token is already stored as {name}. Keep it?"):
        return swap.add(name, stored)
    print(f"""
{name} needs a token of that account, valid for one year.
Sign in to claude.ai in your browser as that account first: the token belongs to whichever account
approves it. If the browser shows another account, open the link in a private window.
""")
    if yes("Run `claude setup-token` now?"):
        claude("setup-token")
    return swap.add(name, read_hidden("Paste the token (it stays hidden), then press Enter: "))


def setup(swap):
    print(choose_main(swap))
    while not swap.fallbacks() or yes(f"Fallbacks: {', '.join(swap.fallbacks())}. Add another?", False):
        print(add(swap))
    swap.install()
    return f"\n{swap.status()}\n\nReady. Open sessions pick this up by themselves."


def uninstall(swap):
    if not yes(f"Remove the hook, the stored tokens and {swap.dir}?", False):
        return "Nothing removed."
    swap.uninstall()
    return "Removed. Your main login is untouched. Now run: uv tool uninstall ccswap"


def run(verb="status", *args):
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    folder = os.environ.get("CCSWAP_TEST_TOKENS") or (None if sys.platform == "darwin" else config_dir / "ccswap" / "tokens")
    exe = Path(shutil.which(sys.argv[0]) or sys.argv[0]).absolute()
    swap = Swap(config_dir, exe, TokenFiles(folder) if folder else Keychain(), signed_in_account, probe, notify)
    if verb in ("help", "-h", "--help"):
        return USAGE
    if verb == "on":
        times = [a for a in args if ":" in a]
        names = [a for a in args if ":" not in a]
        swap.on(names[0] if names else None, parse_until(times[0], swap.now()) if times else None)
        return swap.status()
    if verb == "off":
        swap.off()
        return swap.status()
    if verb == "hook":
        return swap.hook(json.loads(sys.stdin.buffer.read()))  # UTF-8, whatever the system encoding
    interactive = {"setup": setup, "main": choose_main, "add": add, "uninstall": uninstall}
    plain = {"status": swap.status, "check": swap.check, "helper": swap.helper, "remove": swap.remove}
    most = {"add": 1, "check": 1, "helper": 1, "remove": 1}.get(verb, 0)
    if verb not in {**interactive, **plain} or len(args) > most or (verb in ("helper", "remove") and not args):
        raise Problem(f"cannot run: ccswap {' '.join((verb, *args))}\n\n{USAGE}")
    if verb in interactive:
        need_terminal()
        return interactive[verb](swap, *args)
    return plain[verb](*args)


def main():
    try:
        print(run(*sys.argv[1:]))
    except Problem as problem:
        sys.exit(f"ccswap: {problem}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nccswap: cancelled")
