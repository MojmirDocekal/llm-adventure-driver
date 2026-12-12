#!/usr/bin/env python3
"""
Semi-autonomous Colossal Cave Adventure player.

Runs `advent`, asks a z.ai GLM-Flash model for the next move, shows it to you,
and sends it once you press ENTER (you can also type your own command instead).

Usage:
    export ZAI_API_KEY=...          # from https://z.ai  (OpenAI-compatible)
    python3 play_advent.py                    # normal LLM play
    python3 play_advent.py --model glm-4-flash --base-url https://open.bigmodel.cn/api/paas/v4
    python3 play_advent.py --heuristic        # no API key needed (dumb test player)

At the confirmation prompt:
    ENTER   -> send the proposed command
    word(s) -> send your own command instead
    q       -> quit the game (saves nothing, adventure has no save here)
"""

import argparse
import collections
import os
import re
import shlex
import shutil
import pty
import select
import subprocess
import sys
import time
import json
import urllib.request
import urllib.error

PROMPT = "> "          # game prompt
READ_TIMEOUT = 5.0     # max seconds to wait for a full response
QUIET = 0.35           # silence window meaning "response finished"

# ---------------- cosmetic layer (display only, log stays raw) -------------
class C:
    RESET = "\033[0m"; BOLD = "\033[1m"; DIM = "\033[2m"
    RED = "\033[31m"; GREEN = "\033[32m"; YELLOW = "\033[33m"
    BLUE = "\033[34m"; MAGENTA = "\033[35m"; CYAN = "\033[36m"


def decorate(text):
    """Add colors + emoji to game output for human eyes only."""
    out = []
    for line in text.splitlines(keepends=True):
        s = line.rstrip("\n")
        nl = line[len(s):]
        low = s.lower().strip()
        if re.search(r"score\s*:\s*\d+.*moves\s*:\s*\d+", low):          # status bar
            t = f"{C.CYAN}{C.BOLD}{s.strip()}{C.RESET}"
        elif re.match(r"you scored|scored \d+ out of", low):
            t = f"{C.CYAN}{C.BOLD}🧭 {s.strip()}{C.RESET}"
        elif re.match(r"(there (is|are)|on the |something)", low) and re.search(r"here|nearby|lying|ground", low):
            t = f"{C.GREEN}📦 {s.strip()}{C.RESET}"
        elif "treasure" in low:
            t = f"{C.YELLOW}✨ {s.strip()}{C.RESET}"
        elif "pitch black" in low or "grue" in low:
            t = f"{C.BLUE}🕯️ {s.strip()}{C.RESET}"
        elif "died" in low or "death" in low:
            t = f"{C.BOLD}{C.RED}💀 {s.strip()}{C.RESET}"
        elif low in ("ok", "taken.", "dropped.", "done."):
            t = f"{C.DIM}{C.GREEN}✔ {s.strip()}{C.RESET}"
        elif re.match(r"(you can't|you don't|there's no|it's not|you can not|you have)", low):
            t = f"{C.DIM}{C.RED}{s.strip()}{C.RESET}"
        elif low == ">":                                               # bare prompt
            t = f"{C.BOLD}{C.MAGENTA}>{C.RESET} "
        elif s.startswith(">") and s[1:2] == " ":                       # echoed command
            t = f"{C.BOLD}{C.MAGENTA}>{C.RESET} {C.BOLD}{s[2:].strip()}{C.RESET}"
        else:
            t = s
        out.append(t + nl)
    return "".join(out)


class Game:
    """Wraps the advent process on a pty (so its stdio stays unbuffered);
    reads output until a prompt or silence."""

    def __init__(self, cmd_list):
        self.master, slave = pty.openpty()
        self.proc = subprocess.Popen(
            cmd_list,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
        os.close(slave)  # child keeps its copy
        self.log = open(os.path.expanduser("~/advent_session.log"), "a", encoding="utf-8")

    def _read_chunk(self, wait):
        """One os.read on the pty master; '' on EOF/error."""
        r, _, _ = select.select([self.master], [], [], wait)
        if not r:
            return None  # quiet, no data
        try:
            data = os.read(self.master, 4096)
        except OSError:  # EIO: child exited, pty closed
            return ""
        return data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")

    def read_until_prompt(self, timeout=READ_TIMEOUT):
        """Collect output until it ends with the game prompt or goes quiet."""
        chunks, deadline = [], time.time() + timeout
        last_data = time.time()
        while time.time() < deadline:
            chunk = self._read_chunk(0.05)
            if chunk is None:                       # nothing available
                if chunks and time.time() - last_data > QUIET:
                    break
                continue
            if chunk == "":                         # EOF - game exited
                break
            chunks.append(chunk)
            last_data = time.time()
            if "".join(chunks).rstrip().endswith(PROMPT.strip()):
                break
        text = "".join(chunks)
        self.log.write("\n===== GAME >>> =====\n" + text)
        self.log.flush()
        return text

    def send(self, command):
        self.log.write("\n===== <<< PLAYER: " + command.strip() + "\n")
        self.log.flush()
        os.write(self.master, (command.strip() + "\n").encode())

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        try:
            if self.alive():
                os.write(self.master, b"quit\ny\n")
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except OSError:
            pass
        os.close(self.master)
        self.log.close()


def llm_command(base_url, api_key, model, history, game_text):
    """Ask the LLM for exactly one adventure command."""
    system = (
        "You are an expert player of the 1976 Colossal Cave Adventure game. "
        "You get the latest game output and must reply with EXACTLY ONE command "
        "(one to three plain words, e.g. 'go north', 'take lamp', 'enter building', "
        "'look'). No explanations, no quotes, no punctuation, one line only. "
        "Prefer exploring systematically: carry the lamp, collect treasures, "
        "keep track of where you are. If the output shows a question, answer it "
        "with the appropriate short word. Never repeat a move that just failed "
        "or that returned you to the same place; if stuck, vary your approach."
    )
    msgs = [{"role": "system", "content": system}]
    for cmd, resp in history[-8:]:
        msgs.append({"role": "user", "content": resp[-900:]})
        msgs.append({"role": "assistant", "content": cmd})
    msgs.append({"role": "user",
                 "content": game_text[-1500:] + "\n\nYour next command (one line, only the command):"})

    body = json.dumps({"model": model, "messages": msgs, "temperature": 0.4, "max_tokens": 20}).encode()
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
    )
    reply = None
    for attempt in range(4):                    # retry on rate limits / hiccups
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                reply = json.loads(r.read())["choices"][0]["message"]["content"].strip()
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 529) and attempt < 3:
                wait = 3 * (attempt + 1)
                print(f"[LLM {e.code} rate-limited, waiting {wait}s...]", file=sys.stderr)
                time.sleep(wait)
                continue
            print(f"[LLM error: {e}] falling back", file=sys.stderr)
            break
        except Exception as e:
            print(f"[LLM error: {e}] falling back", file=sys.stderr)
            break
    if reply is None:
        return fallback_command()
    # sanitize: first line, strip decorations, keep it short
    reply = reply.splitlines()[0].strip().strip('"').strip(">")
    for prefix in ("command:", "i would ", "let's "):
        if reply.lower().startswith(prefix):
            reply = reply[len(prefix):].strip()
    words = reply.split()[:5]
    return " ".join(words) if words else "look"


HEURISTIC_CYCLE = ["take lamp", "enter building", "take food", "take keys", "take bottle",
                   "look", "go west", "go south", "go down", "go up", "go east", "go north"]

_FALLBACK_N = 0
SYSTEM_RULES = (
    "You are an expert player of the 1976 Colossal Cave Adventure game. "
    "Reply with EXACTLY ONE command: one to three plain words, e.g. 'go north', "
    "'take lamp', 'enter building', 'look'. No explanations, no quotes, "
    "one line only. Explore systematically: carry the lamp, collect treasures, "
    "remember where you are. If the game asks a question, answer it with a "
    "short word. Never repeat a move that just failed or that returned you to "
    "the same place; if stuck, vary your approach or use the walkthrough "
    "excerpt you are given. Do NOT follow the walkthrough blindly — prefer "
    "normal play until you detect you are going in circles."
)


def fallback_command():
    """No LLM available - keep moving instead of looping on 'look'."""
    global _FALLBACK_N
    cmd = HEURISTIC_CYCLE[_FALLBACK_N % len(HEURISTIC_CYCLE)]
    _FALLBACK_N += 1
    return "look" if cmd.startswith(("take", "enter", "look")) else cmd


def find_nanobot():
    return shutil.which("nanobot") or os.path.expanduser("~/.local/bin/nanobot")


WALK_DIR = os.path.expanduser("~/games/walkthroughs")
WALK_BUDGET = 2400      # chars of walkthrough fed per turn


def walk_path_for(stem):
    return os.path.join(WALK_DIR, stem + ".txt")


def fetch_walkthrough(nanobot_bin, stem, opening_text):
    """Ask the nanobot agent (has web access) to find and save a walkthrough.
    One-time per game; result is cached in ~/games/walkthroughs/."""
    os.makedirs(WALK_DIR, exist_ok=True)
    path = walk_path_for(stem)
    prompt = (
        f"The user is about to play the interactive fiction game with story file "
        f"'{stem}.z-code'. Opening text: \"{opening_text[:200]}\". "
        "Identify the game, then find a full plain-text walkthrough for it. Good "
        "sources: IFDB (ifdb.org — the game page's Walkthrough/Spoiler link), the "
        "IF Archive's if-archive/solutions directory, or reputable fansites. "
        f"Save ONLY the walkthrough text (plain text, no HTML, no commentary) into "
        f"the file {path} — create the directory if needed. Then reply with exactly "
        "one line: WALKTHROUGH SAVED"
    )
    try:
        subprocess.run(
            [nanobot_bin, "agent", "--classic", "--no-markdown", "--no-logs", "-m", prompt],
            capture_output=True, text=True, timeout=180,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"[walkthrough fetch failed: {e}]", file=sys.stderr)
        return False
    return os.path.exists(path) and os.path.getsize(path) > 200


def load_walkthrough(stem):
    path = walk_path_for(stem)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(WALK_BUDGET).strip()
    except OSError:
        return None


def llm_command_nanobot(nanobot_bin, history, game_text, walk=None, loop_cmd=None):
    """Ask the local nanobot agent CLI (uses its configured model preset)."""
    turns = "".join(
        f"--- previous command: {c}\n{r[-400:]}\n" for c, r in history[-3:]
    )
    prompt = (SYSTEM_RULES
              + "\n\nRECENT GAME OUTPUT:\n" + turns
              + "\nCURRENT GAME OUTPUT:\n" + game_text[-1200:])
    if walk:
        prompt += ("\n\nWALKTHROUGH EXCERPT (for orientation; follow it only "
                   "from the step matching your current location):\n" + walk)
    if loop_cmd:
        prompt += (f"\n\nWARNING: You are stuck in a loop repeating '{loop_cmd}' "
                   "and getting nowhere. Break the loop: try a different direction, "
                   "examine or use items, or take the NEXT step from the walkthrough "
                   "starting at the last point you recognize. Do not go back the way "
                   "you came.")
    prompt += "\n\nYour next command (one line, only the command):"
    try:
        res = subprocess.run(
            [nanobot_bin, "agent", "--classic", "--no-markdown", "--no-logs", "-m", prompt],
            capture_output=True, text=True, timeout=90,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"[nanobot error: {e}] falling back", file=sys.stderr)
        return fallback_command()
    # output has a banner; the reply is the last non-empty line
    lines = [l.strip() for l in res.stdout.splitlines() if l.strip()]
    reply = lines[-1] if lines else ""
    if not reply or len(reply.split()) > 6:
        print(f"[nanobot odd reply: {reply!r}] falling back", file=sys.stderr)
        return fallback_command()
    return " ".join(reply.split()[:5])


def heuristic_command(turn):
    return HEURISTIC_CYCLE[turn % len(HEURISTIC_CYCLE)]


def main():
    ap = argparse.ArgumentParser(description="LLM plays Colossal Cave Adventure (with human confirm)")
    ap.add_argument("--base-url", default="https://api.z.ai/api/paas/v4",
                    help="OpenAI-compatible API base (default: z.ai international)")
    ap.add_argument("--model", default="glm-4.5-flash",
                    help="model name (default: glm-4.5-flash; Zhipu CN: glm-4-flash)")
    ap.add_argument("--api-key", default=os.environ.get("ZAI_API_KEY"),
                    help="API key (default: $ZAI_API_KEY)")
    ap.add_argument("--heuristic", action="store_true",
                    help="no LLM - dumb scripted test player")
    ap.add_argument("--plain", action="store_true",
                    help="disable colors/emoji cosmetics")
    ap.add_argument("--cmd", default="advent",
                    help="game command to run (default 'advent'), e.g. "
                         "'dfrotz ~/games/zork1.z5'")
    ap.add_argument("--llm", choices=("nanobot", "api"), default="nanobot",
                    help="brain: local nanobot CLI (default) or direct z.ai API")
    ap.add_argument("--nanobot-bin", default=find_nanobot(),
                    help="path to the nanobot CLI")
    ap.add_argument("--walkthrough", choices=("auto", "off"), default="auto",
                    help="auto: fetch a walkthrough via nanobot once per game "
                         "and feed it as anti-loop context (default); off: skip")
    args = ap.parse_args()

    if args.llm == "api" and not args.heuristic and not args.api_key:
        sys.exit("No API key. Set ZAI_API_KEY, use --llm nanobot, or --heuristic.")
    if args.llm == "nanobot" and not os.path.exists(args.nanobot_bin):
        sys.exit(f"nanobot CLI not found at {args.nanobot_bin}")

    game = Game([os.path.expanduser(t) for t in shlex.split(args.cmd)])

    def show(text):
        print(text if args.plain else decorate(text), end="")

    if not args.plain:
        brain = "heuristic" if args.heuristic else args.llm
        print(f"{C.BOLD}{C.MAGENTA}🐉 LLM text-adventure driver{C.RESET}"
              f"{C.DIM} — game: {args.cmd} · brain: {brain}{C.RESET}")
        suggest_fmt = ("\n{C.BOLD}🤖 turn {turn}{C.RESET}{C.DIM} │ suggests{C.RESET} "
                       "{C.GREEN}{C.BOLD}«{cmd}»{C.RESET}".format(C=C, turn="{turn}", cmd="{cmd}"))
        confirm_fmt = f"{C.DIM}[⏎ send │ type your own │ q quit]{C.RESET} > "
    else:
        suggest_fmt = "\n--- turn {turn} | LLM suggests: {cmd}"
        confirm_fmt = "[Enter=send | type your own | q=quit] > "
    history = []   # list of (command, response)
    turn = 0
    try:
        # startup: instructions question
        out = game.read_until_prompt()
        show(out)
        if "instructions" in out.lower():
            game.send("no")
            out = game.read_until_prompt()
            show(out)

        # --- walkthrough: cached in ~/games/walkthroughs/, fetched once ---
        walk = None
        stem = os.path.splitext(os.path.basename(
            shlex.split(args.cmd)[-1]))[0]
        if args.walkthrough == "auto":
            walk = load_walkthrough(stem)
            if walk is None:
                print(f"\n[no walkthrough for '{stem}' — asking nanobot to "
                      f"find and save one to {WALK_DIR}/ (one-time, may take a "
                      "minute or two)...]")
                if fetch_walkthrough(args.nanobot_bin, stem, out):
                    walk = load_walkthrough(stem)
                    print("[walkthrough saved — it will be reused on future "
                          "runs]")
                else:
                    print("[no walkthrough obtained — playing without it]")

        while game.alive():
            turn += 1
            # loop detection: same (command, response-prefix) >=3 times lately
            loop_cmd = None
            if len(history) >= 3:
                sigs = [(c, r.strip()[:80]) for c, r in history[-6:]]
                top, n = collections.Counter(sigs).most_common(1)[0]
                if n >= 3:
                    loop_cmd = top[0][0]
                    print(f"\n[{C.YELLOW}⚡ loop detected on '{loop_cmd}' — "
                          f"nudging the LLM{C.RESET}]") if not args.plain else \
                        print(f"\n[loop detected on '{loop_cmd}' — nudging the LLM]")
            if args.heuristic:
                cmd = heuristic_command(turn)
            elif args.llm == "nanobot":
                cmd = llm_command_nanobot(args.nanobot_bin, history, out,
                                          walk=walk, loop_cmd=loop_cmd)
            else:
                cmd = llm_command(args.base_url, args.api_key, args.model, history, out)

            print(suggest_fmt.format(turn=turn, cmd=cmd))
            try:
                answer = input(confirm_fmt).strip()
            except EOFError:
                answer = ""       # non-interactive: auto-confirm

            if answer.lower() in ("q", "quit!", "exit"):
                game.send("quit")
                out = game.read_until_prompt()
                show(out)
                if "quit now" in out.lower():
                    game.send("y")
                    out = game.read_until_prompt()
                    show(out)
                break
            if answer:
                cmd = answer      # human override

            game.send(cmd)
            out = game.read_until_prompt()
            show(out)
            history.append((cmd, out))
            if not game.alive():
                break
    finally:
        game.close()
        print(f"\n[transcript saved to ~/advent_session.log]")


if __name__ == "__main__":
    main()
