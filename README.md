# ccswap

When your main Claude account reaches its usage limit, `ccswap` moves Claude Code to another account
of yours, and back to the main one after the reset. Open sessions follow within a few seconds,
without a restart.

## Install

You need [uv](https://docs.astral.sh/uv/) and [Claude Code](https://code.claude.com/docs).

```sh
uv tool install git+https://github.com/kolbasik/ccswap
ccswap setup
```

`setup` asks for two things:

1. **Your main account.** It shows the account Claude Code is signed in to. Say no to sign in to
   another one.
2. **One or more fallback accounts.** For each it runs `claude setup-token`, which opens the browser.
   Sign in there as the fallback account first: the token belongs to whichever account approves it.

Update with `uv tool upgrade ccswap`.

## What happens at a limit

- **Main account at its limit:** you get a notification and Claude Code moves to the first fallback
  that is ready. Press Esc, then type `continue`.
- **Fallback at its limit too:** the next one takes over. Type `continue`.
- **Every account at its limit:** Claude Code goes back to the main account, and the notification
  says when each one resets.
- **Main account reset:** Claude Code goes back to it by itself, up to 5 minutes later.

Fallbacks are used in the order you add them. While one is in use, Claude Code's header says "API
Usage Billing"; the usage still counts against that account's subscription.

## Commands

| Command | What it does |
|---|---|
| `ccswap status` | Which account is in use and until when, and which fallbacks are ready |
| `ccswap main` | Choose the main account |
| `ccswap add [name]` | Add a fallback account, or replace its token |
| `ccswap remove <name>` | Remove a fallback account |
| `ccswap on [name] [HH:MM]` | Use a fallback now, until that time or until `ccswap off` |
| `ccswap off` | Back to the main account |
| `ccswap check [name]` | Try the stored tokens with one small request each |
| `ccswap uninstall` | Remove the hook, the tokens and the state. Run it before `uv tool uninstall ccswap` |

## Before you use it

- **Use only accounts that are yours.** Anthropic says plan limits
  [assume "ordinary, individual usage"](https://code.claude.com/docs/en/legal-and-compliance) and may
  act on accounts that go beyond it. Moving between subscriptions at a limit may count as that.
- **Check your company's rules** before company code goes through a private account.
- When your company's managed settings force how you sign in, `ccswap` does not switch.

## How it works

`setup` adds one `StopFailure` hook to `~/.claude/settings.json`. When a turn ends on a usage limit,
the hook adds Claude Code's own [`apiKeyHelper`](https://code.claude.com/docs/en/settings-reference#apikeyhelper)
setting, which hands Claude Code the fallback token. After the reset the setting is removed again.
Your main login is never read or changed.

When a fallback is refused, `ccswap` sends one small request on its token to see whether it is really
at its limit, and until when.

Tokens are kept in the macOS keychain. On Linux and Windows they are in files only you can read, in
`~/.claude/ccswap/tokens`, next to where Claude Code keeps its own login there. `ccswap` sends nothing
anywhere itself: every request goes through Claude Code.

## Develop

```sh
uv run python -m unittest discover -s tests
```

`test_cycle.py` drives the installed Claude Code against a mock API with made-up accounts. Run it
after a Claude Code update.
