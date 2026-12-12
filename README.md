# 🐉 LLM Text-Adventure Driver

> ⚠️ **Very alpha.** Written in one evening with an AI assistant, tested only
> on **Linux (Manjaro)** against `advent` (open-adventure 1.21) and
> `dfrotz` 2.55 (Zork I, Dungeon). Expect rough edges — issues and PRs welcome.

A small Python script that lets an LLM play classic text-adventure games
(Colossal Cave Adventure, Zork, Dungeon, …) **with you in the loop**:
the model proposes each move, you confirm it with `Enter`, override it,
or quit — turn by turn.

The "brain" is the [nanobot](https://github.com/nanobot-ai/nanobot) CLI
with whatever model preset it's configured for — no API keys needed.
A direct OpenAI-compatible HTTP mode (e.g. z.ai GLM-Flash) is also built in.

## Prerequisites

- **Linux** (the script drives the game through a pty; developed and tested on
  Manjaro only — macOS will probably work, Windows: try WSL)
- **Python 3.9+** — standard library only, nothing to `pip install`
- **A game**, e.g. one of:
  - `advent` — on Manjaro/Arch: package `open-advent` (AUR);
    Debian/Ubuntu: `bsdgames`
  - a Z-machine interpreter for Infocom games — Manjaro/Arch:
    `sudo pacman -S frotz-dumb` (provides `dfrotz`); Debian/Ubuntu:
    `sudo apt install frotz` — plus the story files themselves
    (**not included**, see Notes below)
- **nanobot CLI** for the default LLM brain — e.g. `uv tool install nanobot-ai`
  or `pipx install nanobot-ai` (optional: only needed for `--llm nanobot`;
  otherwise a z.ai/OpenAI-compatible API key for `--llm api`, or run
  `--heuristic` with no LLM at all)

## Features

- 🕹️ Works with any line-oriented game: `advent`, `dfrotz` (Infocom Z-machine
  games), anything that prompts for text
- 🤖 LLM proposes moves; human confirms each one (hands-off mode possible)
- 🧠 Brain backends: `nanobot` CLI (default, uses its provider failover) or
  direct HTTP to an OpenAI-compatible API
- 🔁 **Anti-loop**: the script detects when the LLM keeps repeating the same
  futile move and nudges it to break out
- 📖 **Walkthrough follower**: on first run it asks nanobot to find a real
  step-by-step command walkthrough (hints pages and plot trees are rejected;
  cached to `~/games/walkthroughs/<game>.txt`). The walkthrough is parsed
  into numbered steps and tracked as you play:
  - default (`--walkthrough auto`): each turn the LLM gets the plan from its
    *current* position — "recently completed steps → NEXT STEPS" — plus a
    nudge to get back on route after straying
  - `--walkthrough strict`: the walkthrough commands are sent directly;
    the LLM only wakes up when a step fails or the game asks something
  - when the walkthrough runs out, play continues in free LLM mode
  (formats understood: `>`-prefixed, numbered/bulleted lists, and plain
  one-command-per-line solve logs)
- 🎨 Modern looks: ANSI colors + emoji decoration (display only — logs and
  LLM context stay raw)
- 📜 Full transcript saved to `~/advent_session.log`
- 💾 `save`/`restore` works through the normal turn flow
- 🐍 Zero dependencies — Python 3 standard library only

## Quick start

```sh
# nanobot brain (recommended, no API key)
python3 play_advent.py

# an Infocom game via dumb-frotz
python3 play_advent.py --cmd "dfrotz ~/games/zork1.z5"

# direct API mode (z.ai example)
export ZAI_API_KEY=...
python3 play_advent.py --llm api --model glm-4.5-flash \
    --base-url https://api.z.ai/api/paas/v4

# no LLM at all (plumbing test)
python3 play_advent.py --heuristic

# follow a walkthrough command-by-command, LLM only recovers on failures
python3 play_advent.py --cmd "dfrotz ~/games/I-0.z5" --walkthrough strict
```

## The turn loop

```
🤖 turn 3 │ suggests «enter building»
[⏎ send │ type your own │ q quit] >
```

- `Enter` — send the proposed command
- anything you type — send that instead
- `q` — quit the game cleanly

## Options

| flag | meaning |
|------|---------|
| `--cmd CMD` | game command to run (default `advent`) |
| `--llm {nanobot,api}` | brain backend (default `nanobot`) |
| `--plain` | disable colors/emoji |
| `--heuristic` | dumb scripted player, no LLM |
| `--model`, `--base-url`, `--api-key` | for `--llm api` |
| `--nanobot-bin` | path to the nanobot CLI |
| `--walkthrough {auto,off}` | `auto` (default): fetch a walkthrough via nanobot once per game, cache it in `~/games/walkthroughs/`, and feed it as anti-loop context |

## How it works

1. The game runs as a child process on a **pty** (many interpreters only
   flush properly on a tty).
2. Output is read until the game's prompt (`> `) or a short silence window.
3. The last few turns plus the current output go to the LLM as one
   *reply-with-exactly-one-command* prompt; the answer is sanitized to a
   short command.
4. If the LLM fails (rate limits, timeouts), the script falls back to a
   simple roaming strategy so the game keeps moving.

## Notes

- `save` costs 5 points in the BSD `advent`; Z-machine `save` is free.
  Save files land in the directory you run the script from (give a path
  otherwise) — `~/advent_session.log` records every turn.
- **Game story files are not included and must not be redistributed**
  (most Infocom titles are proprietary). Get them from your own media or
  the many legal freeware releases on the IF Archive; interpreters:
  `frotz-dumb` / `frotz` (Arch/Manjaro), `frotz` (Debian).

## License

MIT — see [LICENSE](LICENSE).
