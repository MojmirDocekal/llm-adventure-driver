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
    python3 play_advent.py --cmd "dfrotz ~/games/zdungeon.z5" --walkthrough strict
                                              # follow a walkthrough step by step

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


STATUS_RE = re.compile(r"score\s*:\s*\d|time\s*:\s*\d|moves\s*:|turns\s*:")
ITEM_RE = re.compile(
    r"^(there (is|are)|you can (also )?see|on the |something)")
HERE_RE = re.compile(r"here|nearby|lying|ground")
BAD_ROOM_RE = re.compile(r"[.!?,;:()\"']")


def decorate(text):
    """Add colors + emoji to game output for human eyes only."""
    out = []
    prev_status = False
    for line in text.splitlines(keepends=True):
        s = line.rstrip("\n")
        nl = line[len(s):]
        low = s.lower().strip()
        if STATUS_RE.search(low) and len(s) < 100:                       # status bar
            t = f"{C.CYAN}{C.BOLD}{s.strip()}{C.RESET}"
            prev_status = True
        elif (prev_status and s.strip() and len(s) <= 45
              and not BAD_ROOM_RE.search(s)):                            # room name
            t = f"{C.BLUE}{C.BOLD}📍 {s.strip()}{C.RESET}"
            prev_status = False
        elif re.match(r"you scored|scored \d+ out of", low):
            t = f"{C.CYAN}{C.BOLD}🧭 {s.strip()}{C.RESET}"
            prev_status = False
        elif ITEM_RE.match(low) and HERE_RE.search(low):
            t = f"{C.GREEN}📦 {s.strip()}{C.RESET}"
            prev_status = False
        elif "treasure" in low:
            t = f"{C.YELLOW}✨ {s.strip()}{C.RESET}"
            prev_status = False
        elif "pitch black" in low or "grue" in low:
            t = f"{C.BLUE}🕯️ {s.strip()}{C.RESET}"
            prev_status = False
        elif "died" in low or "death" in low:
            t = f"{C.BOLD}{C.RED}💀 {s.strip()}{C.RESET}"
            prev_status = False
        elif low in ("ok", "taken.", "dropped.", "done."):
            t = f"{C.DIM}{C.GREEN}✔ {s.strip()}{C.RESET}"
            prev_status = False
        elif re.match(r"(you can't|you don't|there's no|it's not|you can not|you have)", low):
            t = f"{C.DIM}{C.RED}{s.strip()}{C.RESET}"
            prev_status = False
        elif low == ">":                                               # bare prompt
            t = f"{C.BOLD}{C.MAGENTA}>{C.RESET} "
            prev_status = False
        elif s.startswith(">") and s[1:2] == " ":                       # echoed command
            t = f"{C.BOLD}{C.MAGENTA}>{C.RESET} {C.BOLD}{s[2:].strip()}{C.RESET}"
            prev_status = False
        else:
            t = s
            if s.strip():
                prev_status = False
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


def llm_command(base_url, api_key, model, history, game_text, walk_ctx=None):
    """Ask the LLM for exactly one adventure command."""
    system = (
        "You are an expert player of text-adventure / interactive-fiction games. "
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
                 "content": game_text[-1500:]
                 + (("\n\n" + walk_ctx) if walk_ctx else "")
                 + "\n\nYour next command (one line, only the command):"})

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
    "You are an expert player replaying a known walkthrough of this text "
    "adventure. Reply with EXACTLY ONE command: one to three plain words, "
    "e.g. 'north', 'take lamp', 'open window'. No explanations, no quotes, "
    "one line only. The NEXT STEPS list is your plan: normally your next "
    "command IS the first NEXT STEP (expand shorthand: n=north, s=south, "
    "e=east, w=west, u=up, d=down, x=examine, z=wait). Deviate only if the "
    "game output shows you are somewhere unexpected, the step already "
    "failed, or something urgent is happening (darkness, combat, dying). "
    "Never repeat a move that just failed or that returned you to the same "
    "place."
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
FOLLOW_AHEAD = 1500     # chars of upcoming walkthrough steps fed per turn
FOLLOW_BEHIND = 320     # chars of recently completed steps fed for context


def norm_cmd(s):
    """Normalize a command so walkthrough steps match executed commands."""
    s = s.lower().strip()
    s = re.sub(r"\([^)]*\)", " ", s)          # strip (10 points)-style notes
    s = s.replace("'", "").replace('"', "")
    s = re.sub(r"[.,!?;:]", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    words = s.split()
    if words and words[0] == "go":
        words = words[1:]
    abbr = {"n": "north", "s": "south", "e": "east", "w": "west",
            "u": "up", "d": "down", "ne": "northeast", "nw": "northwest",
            "se": "southeast", "sw": "southwest", "x": "examine",
            "z": "wait", "g": "again", "i": "inventory", "l": "look"}
    return " ".join(abbr.get(w, w) for w in words)


FAIL_RE = re.compile(
    r"you can'?t|there (is|are) no (way|exit|passage|staircase)|"
    r"that'?s not a verb|nothing (happens|to |usable)|you don'?t need to|"
    r"not something you", re.I)

QUESTION_RE = re.compile(
    r"which do you mean|what do you want to|are you sure|do you really|"
    r"will you accept|shall i", re.I)


def looks_failed(text):
    """Heuristic: did the game response indicate the command failed?"""
    return bool(FAIL_RE.search(text))


class Walkthrough:
    """Parsed '>'-step walkthrough with a progress pointer.

    Lines between '>' commands become location labels; the pointer advances
    when an executed command matches (shorthand-normalized), with a bounded
    forward resync after detours. follower_context() renders 'recently done
    + NEXT STEPS' for the LLM prompt.
    """

    RESYNC_WINDOW = 60      # far resync for distinctive commands
    NEAR_WINDOW = 5         # movement words match everywhere — near only
    MOVE_WORDS = {"north", "south", "east", "west", "up", "down",
                  "northeast", "northwest", "southeast", "southwest",
                  "look", "wait", "inventory", "again", "enter", "exit"}

    def __init__(self, text):
        self.steps = []                     # [{"cmd": str, "loc": str}]
        loc = None
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith(">"):
                self.steps.append({"cmd": line[1:].strip(), "loc": loc})
            elif re.fullmatch(r"[-=_*.·—]+", line):
                continue                    # decorative separator
            else:
                loc = line
        if not self.steps:
            self._parse_fallback(text)
        self.norm = [norm_cmd(s["cmd"]) for s in self.steps]
        self.pos = 0                        # index of next unexecuted step
        self.miss_streak = 0                # turns since the route last matched
        self.last_ok_turn = -99

    def _parse_fallback(self, text):
        """Second pass: pure command lists, numbered or bulleted lists."""
        lines = []
        for raw in text.splitlines():
            line = raw.strip()
            if (not line or line.startswith("#")
                    or re.fullmatch(r"[-=_*.·—]+", line)):
                continue
            lines.append(line)
        # pure command list (e.g. a saved solve transcript), one per line:
        # accept only if nearly every line starts with a known verb and is short
        bare = [l for l in lines if self._VERB_RE.match(l.lower())
                and len(l) <= 60]
        if len(bare) >= 5 and len(bare) >= 0.8 * len(lines):
            self.steps = [{"cmd": l, "loc": None} for l in bare]
            return
        loc = None
        for line in lines:
            m = self._ITEM_RE.match(line)
            if m and self._VERB_RE.match(m.group(1).lower()) \
                    and len(m.group(1)) <= 45 and len(m.group(1).split()) <= 6:
                cmd = re.sub(r"\s*[-—–].*$", "", m.group(1)).strip()
                self.steps.append({"cmd": cmd, "loc": loc})
            elif not self.steps:
                bm = re.match(r"^\[(.+)\]$", line)
                loc = bm.group(1) if bm else line
            elif re.match(r"^\[(.+)\]$", line):
                loc = line

    # fallback formats for walkthroughs that don't use '>' prefixes:
    # numbered lists ("1. open purse"), bullets ("- open purse"), and
    # pure command lists ("TAKE LAMP", one per line — saved solve logs)
    _ITEM_RE = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+(.+)($|\s*[-—–(])")
    _VERB_RE = re.compile(
        r"^(open|close|take|get|pick|drop|put|go|walk|run|enter|exit|leave|"
        r"n|s|e|w|u|d|ne|nw|se|sw|north|south|east|west|up|down|out|look|l|"
        r"x|z|g|examine|read|move|push|pull|turn|search|unlock|lock|kill|"
        r"attack|wait|again|inventory|i|climb|crawl|hide|board|get in|give|"
        r"show|ask|tell|answer|say|order|buy|eat|drink|wear|remove|buckle|"
        r"unbuckle|fasten|unfasten|light|burn|pour|fill|dig|wave|ring|touch|"
        r"spray|shoot|swing|tie|blow|pray|sleep|wake|jump|swim|listen|smell|"
        r"taste|cut|hit|kick|hitchhike|cross|drop)\b")

    def __len__(self):
        return len(self.steps)

    def finished(self):
        return self.pos >= len(self.steps)

    def peek(self):
        # strip walkthrough annotations: 'take egg (5 points)' -> 'take egg'
        return re.sub(r"\s*\([^)]*\)", "", self.steps[self.pos]["cmd"]).strip()

    def last_loc(self):
        i = min(self.pos, len(self.steps)) - 1
        return (self.steps[i]["loc"] or "unknown") if i >= 0 else "start"

    def try_advance(self, executed):
        """Advance if `executed` matches the route; resync forward on detours."""
        n = norm_cmd(executed)
        if not n or self.finished():
            return False
        if self.norm[self.pos] == n:
            self.pos += 1
            self.miss_streak = 0
            return True
        window = (self.NEAR_WINDOW if all(w in self.MOVE_WORDS for w in n.split())
                  else self.RESYNC_WINDOW)
        for j in range(self.pos + 1, min(self.pos + 1 + window, len(self.steps))):
            if self.norm[j] == n:
                self.pos = j + 1
                self.miss_streak = 0
                return True
        self.miss_streak += 1
        return False

    def follower_context(self, ahead=FOLLOW_AHEAD, behind=FOLLOW_BEHIND):
        done, total, i = [], 0, self.pos - 1
        while i >= 0 and total < behind:
            s = self.steps[i]
            line = f"  [{s['loc'] or '?'}] {s['cmd']}"
            done.insert(0, line)
            total += len(line)
            i -= 1
        nxt, total, i = [], 0, self.pos
        while i < len(self.steps) and total < ahead:
            s = self.steps[i]
            line = f"  [{s['loc'] or '?'}] {s['cmd']}"
            nxt.append(line)
            total += len(line)
            i += 1
        ctx = "WALKTHROUGH FOLLOWER — you are mid-route.\n"
        if done:
            ctx += ("Recently completed steps (the LAST one is where you "
                    "should be now):\n" + "\n".join(done) + "\n")
        ctx += "NEXT STEPS in order (normally issue the FIRST one now):\n"
        ctx += "\n".join(nxt)
        return ctx


def walk_path_for(stem):
    return os.path.join(WALK_DIR, stem + ".txt")


def _parse_step_count(path):
    """How many playable steps a saved walkthrough file parses into."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return len(Walkthrough(f.read()))
    except OSError:
        return 0


def fetch_walkthrough(nanobot_bin, stem, opening_text):
    """Ask the nanobot agent (has web access) to find and save a walkthrough.
    One-time per game; result is cached in ~/games/walkthroughs/. The result
    must parse into actual commands — hint sheets and plot trees are rejected
    and one retry with a stricter prompt is attempted."""
    os.makedirs(WALK_DIR, exist_ok=True)
    path = walk_path_for(stem)
    base = (
        f"The user is about to play the interactive fiction game with story file "
        f"'{stem}.z-code'. Opening text: \"{opening_text[:200]}\". "
        "Identify the game, then find a full STEP-BY-STEP COMMAND WALKTHROUGH "
        "for it: the exact player commands in order, one per line, ideally each "
        "on a line starting with '>'. This must be a walkthrough of commands — "
        "NOT a hints page, NOT Invisiclues, NOT a plot tree or travelogue. Good "
        "sources: the IFDB (ifdb.org) game page's Walkthrough/Spoiler link, "
        "stepwise solution files in the IF Archive's if-archive/solutions "
        "directory, or reputable fansites. "
        f"Save ONLY the walkthrough commands (plain text, no HTML, no "
        f"commentary) into the file {path} — create the directory if needed. "
        "If you cannot find a true command-by-command walkthrough, save "
        "nothing and reply exactly: NO STEPWISE WALKTHROUGH. "
        "If you saved the file, reply with exactly one line: WALKTHROUGH SAVED"
    )
    strict = (
        "The previous document was rejected because it contained no player "
        "commands. Find a walkthrough consisting ONLY of commands the player "
        "types, in order — like:\n> open mailbox\n> north\n> take lamp\n"
        "Suitable sources: IFDB walkthrough links, '.step' or 'walkthrough' "
        "files in if-archive/solutions, transcripts, fan sites. If none "
        "exists, save nothing and reply NO STEPWISE WALKTHROUGH. Otherwise "
        f"save the commands only into {path} and reply WALKTHROUGH SAVED"
    )
    for attempt, prompt in enumerate((base, strict)):
        try:
            subprocess.run(
                [nanobot_bin, "agent", "--classic", "--no-markdown", "--no-logs", "-m", prompt],
                capture_output=True, text=True, timeout=180,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            print(f"[walkthrough fetch failed: {e}]", file=sys.stderr)
            return False
        if os.path.exists(path) and _parse_step_count(path) >= 3:
            return True
        if os.path.exists(path):
            os.remove(path)          # junk (hints/plot tree) — don't keep it
    return False


def load_walkthrough(stem):
    path = walk_path_for(stem)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def llm_command_nanobot(nanobot_bin, history, game_text, walk_ctx=None,
                        loop_cmd=None, note=None):
    """Ask the local nanobot agent CLI (uses its configured model preset)."""
    turns = "".join(
        f"--- previous command: {c}\n{r[-400:]}\n" for c, r in history[-3:]
    )
    prompt = (SYSTEM_RULES
              + "\n\nRECENT GAME OUTPUT:\n" + turns
              + "\nCURRENT GAME OUTPUT:\n" + game_text[-1200:])
    if walk_ctx:
        prompt += "\n\n" + walk_ctx
    if note:
        prompt += "\n\nNOTE: " + note
    if loop_cmd:
        prompt += (f"\n\nWARNING: You are stuck in a loop repeating '{loop_cmd}' "
                   "and getting nowhere. Break the loop: try a different direction, "
                   "examine or use items, or take the FIRST NEXT STEP from the "
                   "walkthrough. Do not go back the way you came.")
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
    ap.add_argument("--walkthrough", choices=("auto", "strict", "off"),
                    default="auto",
                    help="auto: track progress, feed upcoming walkthrough "
                         "steps as the plan each turn (default); strict: send "
                         "walkthrough commands directly, LLM only recovers on "
                         "failures; off: skip")
    args = ap.parse_args()

    if args.llm == "api" and not args.heuristic and not args.api_key:
        sys.exit("No API key. Set ZAI_API_KEY, use --llm nanobot, or --heuristic.")
    if args.llm == "nanobot" and not os.path.exists(args.nanobot_bin):
        sys.exit(f"nanobot CLI not found at {args.nanobot_bin}")

    cmd_list = shlex.split(args.cmd)
    # dfrotz without flags: disable MORE pagination so turns read cleanly
    if (cmd_list and os.path.basename(cmd_list[0]).startswith("dfrotz")
            and not any(a.startswith("-") for a in cmd_list[1:])):
        cmd_list.insert(1, "-m")
    game = Game([os.path.expanduser(t) for t in cmd_list])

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
    ends_nl = {"ok": True}

    def show(text):
        print(text if args.plain else decorate(text), end="")
        ends_nl["ok"] = bool(text) and text.endswith("\n")

    def note(msg):
        # keep status messages off the game's bare '> ' prompt line
        print(("" if ends_nl["ok"] else "\n") + msg)

    def human_confirm():
        try:
            return input(confirm_fmt).strip()
        except EOFError:
            return ""          # non-interactive: auto-confirm

    def quit_sequence():
        game.send("quit")
        o = game.read_until_prompt()
        show(o)
        if "quit now" in o.lower():
            game.send("y")
            o = game.read_until_prompt()
            show(o)

    try:
        # startup: instructions question
        out = game.read_until_prompt()
        show(out)
        if "instructions" in out.lower():
            game.send("no")
            out = game.read_until_prompt()
            show(out)

        # --- walkthrough: cached in ~/games/walkthroughs/, fetched once ---
        walk_obj = None
        stem = os.path.splitext(os.path.basename(
            shlex.split(args.cmd)[-1]))[0]
        if args.walkthrough != "off":
            text = load_walkthrough(stem)
            if text is None:
                note(f"[no walkthrough for '{stem}' — asking nanobot to "
                     f"find and save one to {WALK_DIR}/ (one-time, may take a "
                     "minute or two)...]")
                if fetch_walkthrough(args.nanobot_bin, stem, out):
                    text = load_walkthrough(stem)
                    note("[walkthrough saved — it will be reused on future "
                         "runs]")
                else:
                    note("[no step-by-step walkthrough found — playing "
                         "without it (hints pages don't count)]")
            if text:
                walk_obj = Walkthrough(text)
                if len(walk_obj) == 0:
                    note("[cached walkthrough has no usable steps — playing "
                         "without it]")
                    walk_obj = None
                else:
                    mode = ("following strictly; LLM recovers on failures"
                            if args.walkthrough == "strict"
                            else "fed as an on-route plan each turn")
                    note(f"[walkthrough loaded: {len(walk_obj)} steps — {mode}]")

        seen_finished = False
        while game.alive():
            turn += 1
            strict = args.walkthrough == "strict" and walk_obj is not None
            if strict and walk_obj.finished():
                strict = False
                if not seen_finished:
                    seen_finished = True
                    note("[walkthrough finished — switching to free LLM "
                         "play]" if args.plain else
                         f"[{C.YELLOW}📖 walkthrough finished — switching "
                         f"to free LLM play{C.RESET}]")

            # loop detection: same (command, response-prefix) >=3 times lately
            loop_cmd = None
            if len(history) >= 3:
                sigs = [(c, r.strip()[:80]) for c, r in history[-6:]]
                top, n = collections.Counter(sigs).most_common(1)[0]
                if n >= 3:
                    loop_cmd = top[0][0]
                    note(f"[{C.YELLOW}⚡ loop detected on '{loop_cmd}' — "
                         f"nudging the LLM{C.RESET}]" if not args.plain else
                         f"[loop detected on '{loop_cmd}' — nudging the LLM]")

            walk_ctx = None
            if walk_obj is not None and args.walkthrough == "auto":
                walk_ctx = walk_obj.follower_context()
                if walk_obj.miss_streak >= 4:
                    walk_ctx += (f"\n\nNOTE: you have strayed off the walkthrough "
                                 f"route for {walk_obj.miss_streak} turns (last "
                                 f"matched location: {walk_obj.last_loc()}). "
                                 f"Handle one urgent thing if needed, then get "
                                 f"back on the route — the NEXT STEPS show the way.")

            if strict:
                cmd = walk_obj.peek()
            elif args.heuristic:
                cmd = heuristic_command(turn)
            elif args.llm == "nanobot":
                cmd = llm_command_nanobot(args.nanobot_bin, history, out,
                                          walk_ctx=walk_ctx, loop_cmd=loop_cmd)
            else:
                cmd = llm_command(args.base_url, args.api_key, args.model,
                                  history, out, walk_ctx=walk_ctx)

            step_note = ""
            if walk_obj is not None and not walk_obj.finished() \
                    and (strict or turn - walk_obj.last_ok_turn <= 2):
                s = walk_obj.steps[walk_obj.pos]
                if args.plain:
                    step_note = (f"  | step {walk_obj.pos + 1}/"
                                 f"{len(walk_obj)}: {s['cmd']}")
                else:
                    step_note = (f"  {C.DIM}📖 step {walk_obj.pos + 1}/"
                                 f"{len(walk_obj)}: {s['cmd']}{C.RESET}")
            print(suggest_fmt.format(turn=turn, cmd=cmd) + step_note)

            answer = human_confirm()
            if answer.lower() in ("q", "quit!", "exit"):
                quit_sequence()
                break
            if answer:
                cmd = answer      # human override

            game.send(cmd)
            out = game.read_until_prompt()
            show(out)
            history.append((cmd, out))
            if walk_obj is not None and walk_obj.try_advance(cmd):
                walk_obj.last_ok_turn = turn

            # strict mode: recover with the LLM when a step fails or the game asks
            if strict and not walk_obj.finished() \
                    and (looks_failed(out) or QUESTION_RE.search(out)):
                note("[walkthrough step failed — asking the brain for a "
                     "recovery move]" if args.plain else
                     f"[{C.YELLOW}📖 walkthrough step failed — asking the "
                     f"brain for a recovery move{C.RESET}]")
                rec = llm_command_nanobot(
                    args.nanobot_bin, history, out,
                    walk_ctx=walk_obj.follower_context(),
                    note="The planned walkthrough step just failed or did "
                         "nothing. Reply with one command that recovers (fix "
                         "the location, take a needed item first, or redo the "
                         "step correctly).")
                note(f"--- recovery: {rec}" if args.plain else
                     f"{C.DIM}🤖 recovery: «{rec}»{C.RESET}")
                answer2 = human_confirm()
                if answer2.lower() in ("q", "quit!", "exit"):
                    quit_sequence()
                    break
                if answer2:
                    rec = answer2   # human override
                game.send(rec)
                out = game.read_until_prompt()
                show(out)
                history.append((rec, out))
                if walk_obj.try_advance(rec):
                    walk_obj.last_ok_turn = turn
            if not game.alive():
                break
    finally:
        game.close()
        print(f"\n[transcript saved to ~/advent_session.log]")


if __name__ == "__main__":
    main()
