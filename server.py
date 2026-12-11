#!/usr/bin/env python3
"""
Jarvis — local bridge between the browser HUD and the Claude Code CLI.

Everything runs on this machine. The brain is `claude -p` on your own
subscription (no API key); speech-out is a local Piper voice, falling back
to the OS voice (macOS `say`, Windows SAPI, espeak on Linux); the
conversation lives in Claude Code's own session store so it survives
restarts.

    python3 server.py            # http://127.0.0.1:8787   (py server.py on Windows)
"""

import json
import os
import signal
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST, PORT = "127.0.0.1", int(os.environ.get("JARVIS_PORT", "8787"))
IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
EXE = ".exe" if IS_WIN else ""
# On Windows the CLI may be claude.exe or claude.cmd; Popen needs the full path.
CLAUDE = shutil.which("claude") or "claude"
DEFAULT_VOICE = "Daniel" if IS_MAC else "en_GB-alan-medium"
ROOT = Path(__file__).resolve().parent
UI = ROOT / "ui"
STATE = ROOT / "state"
STATE.mkdir(exist_ok=True)
SESSION_FILE = STATE / "session.json"
MEMORY_FILE = STATE / "memory.md"

VOICE_FILE = STATE / "voice.json"

# The serious ones. macOS also ships novelty voices (Bubbles, Zarvox,
# Trinoids...) which `mailctl`-style listing picks up but nobody wants
# reading their email; they stay available by exact name.
VOICES = {
    "daniel":   {"name": "Daniel",   "note": "British, measured - the Jarvis default"},
    "serena":   {"name": "Serena",   "note": "British, warmer"},
    "moira":    {"name": "Moira",    "note": "Irish"},
    "karen":    {"name": "Karen",    "note": "Australian"},
    "tessa":    {"name": "Tessa",    "note": "South African"},
    "samantha": {"name": "Samantha", "note": "American, the Siri-ish one"},
    "rishi":    {"name": "Rishi",    "note": "Indian English"},
    "aman":     {"name": "Aman",     "note": "Indian English, male"},
    "tara":     {"name": "Tara",     "note": "Indian English, female"},
    "fred":     {"name": "Fred",     "note": "American, old-school robotic"},
    "ralph":    {"name": "Ralph",    "note": "American, low"},
    "albert":   {"name": "Albert",   "note": "novelty, croaky"},
    "whisper":  {"name": "Whisper",  "note": "novelty, breathy"},
    "zarvox":   {"name": "Zarvox",   "note": "novelty, full robot"},
}

VOICE_VERB = re.compile(
    r"\b(change|switch|set|use|make|go|flip|put|swap|talk|speak|sound)\b", re.I)
VOICE_WORD = re.compile(r"\b(voice|accent|speak|sound like|talk like)\b", re.I)
VOICE_ASKING = re.compile(
    r"\b(what|which|list|how many|tell me|available|options|can you change)\b", re.I)


def current_voice():
    return load_json(VOICE_FILE, {}).get("name") or os.environ.get("JARVIS_VOICE", DEFAULT_VOICE)


def set_voice(name):
    save_json(VOICE_FILE, {"name": name})


def installed_voices():
    if not IS_MAC:
        return []
    try:
        out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        for i, tok in enumerate(parts):
            if tok.startswith("en_"):
                found.append(" ".join(parts[:i]))
                break
    return sorted(set(found))


def parse_voice_command(text):
    """Return a voice name if this asks to change the speaking voice."""
    t = (text or "").strip()
    if not t or len(t) > 110 or VOICE_ASKING.search(t):
        return None
    if not VOICE_VERB.search(t):
        return None
    named = {v["name"].lower(): v["name"] for v in VOICES.values()}
    for inst in installed_voices():
        named.setdefault(inst.lower(), inst)
    # piper models: "en_GB-alan-medium" is addressable as "alan"
    for pv in piper_voices():
        named.setdefault(pv.lower(), pv)
        parts = pv.split("-")
        if len(parts) >= 2:
            named.setdefault(parts[1].lower().replace("_", " "), pv)
    for kv in tts_voices().get("kokoro", []):
        named.setdefault(kv.split("_", 1)[-1], kv)
    # longest name first so "Tara" cannot shadow a longer match
    for key in sorted(named, key=len, reverse=True):
        if re.search(r"\b" + re.escape(key) + r"\b", t, re.I):
            # a bare name needs the word voice/accent nearby to count
            if VOICE_WORD.search(t) or VOICE_VERB.search(t):
                return named[key]
    return None


VOICE = os.environ.get("JARVIS_VOICE", DEFAULT_VOICE)
MODEL_FILE = STATE / "model.json"

# This build's catalog accepts family aliases (always the latest in that
# family) and some explicit ids; it rejects claude-opus-5-5 / -sonnet-5-5,
# which postdate it. Aliases are therefore the safer handle.
BRAINS = {
    "opus":   {"id": "opus",   "say": "Opus",   "note": "deepest reasoning, slowest"},
    "sonnet": {"id": "sonnet", "say": "Sonnet", "note": "the daily driver"},
    "haiku":  {"id": "haiku",  "say": "Haiku",  "note": "fastest, cheapest"},
    "fable":  {"id": "fable",  "say": "Fable",  "note": "most capable, priciest"},
}
WORD_NUM = {"five": "5", "four": "4", "one": "1", "point": ".", "and a half": ".5"}

# Model-switch intent. Deliberately permissive about politeness and
# phrasing ("can you change your brain to opus 5, please?") and strict only
# about genuine questions ABOUT models, which must reach the brain instead.
SWITCH_VERB = re.compile(
    r"\b(change|switch|set|use|make|go|flip|put|move|run|swap|load|become)\b", re.I)
FAMILY = re.compile(r"\b(opus|sonnet|haiku|fable)\b", re.I)
# phrasings that are asking ABOUT models, not asking to change one
ASKING = re.compile(
    r"\b(difference|compare|comparison|better|worse|versus|vs\.?|pros|cons|"
    r"which (?:is|one|model)|what(?:'s| is| are)|why|how (?:does|do|much|fast)|"
    r"tell me about|explain|cost|price|pricing|benchmark)\b", re.I)
# "write me a haiku" — the family word is the subject, not the target
NOT_A_MODEL = re.compile(r"\b(?:a|an|the|some|another)\s+(haiku|fable)\b", re.I)


def parse_model_command(text):
    """Return a brain key if this utterance asks to change model, else None."""
    t = (text or "").strip()
    if not t or len(t) > 120:
        return None

    fam = FAMILY.search(t)
    if not fam:
        return None
    if ASKING.search(t) or NOT_A_MODEL.search(t):
        return None

    # bare "Opus." / "opus 5.5"
    if re.fullmatch(r"\W*(opus|sonnet|haiku|fable)\b[\s\d.,]*\W*", t, re.I):
        return fam.group(1).lower()

    verb = SWITCH_VERB.search(t)
    if not verb or verb.start() > fam.start():
        return None          # the verb has to come before the model name

    # "write a haiku about X" / "run the opus report" — a trailing subject
    # clause means the family word probably is not the target
    tail = t[fam.end():].strip(" .,!?")
    if re.match(r"\b(about|on the|for|poem|verse|story)\b", tail, re.I):
        return None

    return fam.group(1).lower()


def current_model():
    return load_json(MODEL_FILE, {}).get("id") or os.environ.get("JARVIS_MODEL", "sonnet")


def set_model(key):
    save_json(MODEL_FILE, {"id": key})


MODEL = os.environ.get("JARVIS_MODEL", "sonnet")

PERSONA = (
    "You are Jarvis, a terse personal assistant speaking aloud to one person. "
    "Answer in 1-3 short sentences unless detail is explicitly asked for. "
    "Never use markdown, bullet points, headings, tables or emoji -- a speech "
    "synthesiser reads your words out loud. Prefer doing the thing over "
    "describing how to do it. If a capability is switched off you simply say "
    "which switch to flip, in one sentence. Never narrate your tool use; just "
    "report the result. "
    "NEVER guess at your own capabilities. If you are unsure whether a tool "
    "can do something, RUN IT and report what it actually said. A refused "
    "tool call or an error message is the answer -- quote it. Do not say a "
    "tool lacks a feature, and never offer to build one, without having tried "
    "it first. "
)
MAIL_PERSONA = (
    "For email use the ./mailctl tool: 'inbox N', 'unread N', 'read ID', "
    "'search TEXT N', and 'draft ID <reply text>'. Always draft replies -- "
    "never use 'send' unless the person says send explicitly in that same "
    "sentence. Summarise mail in plain speech: who it is from, what they want, "
    "and whether it needs a reply. Never read out full email bodies aloud."
)
if IS_MAC:
    PERSONA += MAIL_PERSONA
PERSONA += (
    " The person watches a holographic screen next to you. When they ask about "
    "something visual -- a person, place, animal, object, artwork, building, "
    "event, or anything you would show in a documentary -- put "
    "[[show: Article Title]] just before you start talking about each subject, "
    "where Article Title is the exact English Wikipedia article title for it, "
    "e.g. [[show: Aurora]] or [[show: Great Pyramid of Giza]]. Never invent a "
    "title. Use one tag per subject, up to four, and only for new subjects, so "
    "when you explain several things a window pops up as you reach each one. "
    "The tag puts photos on their screen and is never read aloud; never mention it."
)


class ShowTags:
    """Pull [[show: topic]] tags out of the streamed reply.

    Tags can arrive split across deltas, so an unclosed "[[" is held back
    until it either closes or clearly isn't a tag."""
    TAG = re.compile(r"\[\[\s*show\s*:\s*([^\]]{1,80})\]\]\s*", re.I)

    def __init__(self, out):
        self.buf, self.out = "", out

    def feed(self, chunk):
        self.buf += chunk
        while (m := self.TAG.search(self.buf)):
            self.out.put(("visual", {"q": m.group(1).strip()}))
            self.buf = self.buf[:m.start()] + self.buf[m.end():]
        i = self.buf.rfind("[[")
        if i == -1 and self.buf.endswith("["):
            i = len(self.buf) - 1
        if i != -1 and "]]" not in self.buf[i:] and len(self.buf) - i < 100:
            ready, self.buf = self.buf[:i], self.buf[i:]
        else:
            ready, self.buf = self.buf, ""
        return ready

    def flush(self):
        rest, self.buf = self.buf, ""
        return rest

# A connector is a named bundle of Claude Code tools. Flipping one in the UI
# literally changes what the agent is allowed to reach for on the next turn.
CONNECTORS = {
    "web":    {"name": "Web research",  "meta": "Search + fetch",      "icon": "globe",  "tools": ["WebSearch", "WebFetch"]},
    "files":  {"name": "Files",         "meta": "Read-only, this dir", "icon": "disk",   "tools": ["Read", "Glob", "Grep"]},
    "memory": {"name": "Memory",        "meta": "state/memory.md",     "icon": "brain",  "tools": ["Read", "Write", "Edit"]},
    "mac":    {"name": "Mac control",   "meta": "AppleScript",         "icon": "cmd",    "tools": ["Bash(osascript:*)"], "mac_only": True},
    "cal":    {"name": "Calendar",      "meta": "via AppleScript",     "icon": "cal",    "tools": ["Bash(osascript:*)"], "mac_only": True},
    "music":  {"name": "Music",         "meta": "via AppleScript",     "icon": "wave",   "tools": ["Bash(osascript:*)"], "mac_only": True},
    "mail":   {"mac_only": True, "name": "Mail: read",    "meta": "Inbox, search, read", "icon": "mail",
               "tools": ["Bash(./mailctl inbox:*)", "Bash(./mailctl unread:*)",
                         "Bash(./mailctl read:*)", "Bash(./mailctl search:*)",
                         "Bash(./mailctl accounts:*)", "Bash(./mailctl draft:*)"]},
    "mailsend": {"mac_only": True, "name": "Mail: send",  "meta": "Sends for real",      "icon": "send",
               "tools": ["Bash(./mailctl send:*)"]},
    "browser": {"mac_only": True, "name": "Browser: read", "meta": "Tabs, page text", "icon": "globe",
               "tools": ["Bash(./chromectl tabs:*)", "Bash(./chromectl find:*)",
                         "Bash(./chromectl read:*)"]},
    "browsercontrol": {"mac_only": True, "name": "Browser: act", "meta": "Click, scroll, type", "icon": "cmd",
               "tools": ["Bash(./chromectl open:*)", "Bash(./chromectl activate:*)",
                         "Bash(./chromectl close:*)", "Bash(./chromectl reload:*)",
                         "Bash(./chromectl back:*)", "Bash(./chromectl forward:*)",
                         "Bash(./chromectl click:*)", "Bash(./chromectl scroll:*)",
                         "Bash(./chromectl type:*)", "Bash(./chromectl press:*)",
                         "Bash(./chromectl links:*)"]},
    "whatsapp": {"mac_only": True, "name": "WhatsApp: read", "meta": "Chats and messages", "icon": "chat",
               "tools": ["Bash(./chromectl wa chats:*)", "Bash(./chromectl wa read:*)"]},
    "whatsappsend": {"mac_only": True, "name": "WhatsApp: send", "meta": "Sends for real", "icon": "send",
               "tools": ["Bash(./chromectl wa send:*)"]},
    "shell":  {"name": "Shell",         "meta": "Full bash - careful", "icon": "term",   "tools": ["Bash"]},
}
# Mail, browser and WhatsApp drive Mail.app and Chrome over AppleScript, so
# they only exist on macOS.
CONNECTORS = {k: v for k, v in CONNECTORS.items() if IS_MAC or not v.get("mac_only")}
DEFAULT_ON = ["web", "files", "memory"]
CONF_FILE = STATE / "connectors.json"


# ------------------------------------------------------------------ brain graph
# The centrepiece: a force-directed graph of whatever folder you point Jarvis
# at. Nodes are files and the concepts inside them; edges are [[wikilinks]],
# markdown links, imports, and folder containment.

BRAIN_FILE = STATE / "brain.json"
TEXT_EXT = {".md", ".markdown", ".txt", ".org"}
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".rb", ".go", ".rs",
            ".json", ".yaml", ".yml", ".html", ".css", ".sql"}
SKIP_DIR = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist",
            "build", ".next", "state", ".claude", "Library", ".Trash"}

CATEGORIES = {
    "router":  {"label": "Router",   "color": "#4ADE80"},
    "note":    {"label": "Notes",    "color": "#5EE6D0"},
    "concept": {"label": "Concepts", "color": "#FBBF24"},
    "skill":   {"label": "Skills",   "color": "#60A5FA"},
    "tool":    {"label": "Tools",    "color": "#F472B6"},
    "file":    {"label": "Files",    "color": "#A78BFA"},
    "folder":  {"label": "Worlds",   "color": "#FB923C"},
    "system":  {"label": "System",   "color": "#E8EEF8"},
    # live layer — things you pinned, or the agent actually touched
    "pin":     {"label": "Pinned",   "color": "#F0A845"},
    "task":    {"label": "Tasks",    "color": "#FF8FB1"},
    "touched": {"label": "Touched",  "color": "#FFE066"},
    "app":     {"label": "Apps",     "color": "#7DD3FC"},
    "web":     {"label": "Web",      "color": "#86EFAC"},
    "mail":    {"label": "Mail",     "color": "#C4B5FD"},
}

WIKILINK = re.compile(r"\[\[([^\]|#]+)")
MDLINK = re.compile(r"\]\(([^)\s]+\.(?:md|markdown|txt))\)")
HEADING = re.compile(r"^#{1,3}\s+(.{2,60})$", re.M)
IMPORTS = re.compile(r"(?:from|import|require\()\s*['\"]?([\w./@-]+)")


# ---------------------------------------------------------------- live nodes
# Nodes you add by voice, plus nodes minted automatically from what the agent
# actually touches. Kept separate from the indexed graph: re-indexing never
# destroys them, and "clear nodes" never destroys the index.

NODES_FILE = STATE / "nodes.json"
LIVE_CATS = {"task", "app", "touched", "web", "mail", "pin"}


def live_store():
    d = load_json(NODES_FILE, {})
    d.setdefault("nodes", {})
    d.setdefault("hidden", [])
    return d


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:48] or "node"


def add_live(label, cat="pin", note="", source="voice", link=None):
    d = live_store()
    nid = "live:" + slug(label)
    now = time.time()
    if nid in d["nodes"]:
        n = d["nodes"][nid]
        n["hits"] = n.get("hits", 1) + 1
        n["seen"] = now
        if note:
            n["note"] = note
    else:
        d["nodes"][nid] = {"id": nid, "label": label[:52], "cat": cat, "note": note,
                           "source": source, "created": now, "seen": now, "hits": 1,
                           "link": link}
    if nid in d["hidden"]:
        d["hidden"].remove(nid)
    save_json(NODES_FILE, d)
    return d["nodes"][nid]


def remove_live(query):
    """Delete matching live nodes; suppress matching indexed ones."""
    d = live_store()
    q = (query or "").strip().lower()
    if not q:
        return []
    gone = []
    for nid in list(d["nodes"]):
        n = d["nodes"][nid]
        if q in n["label"].lower() or q in nid.lower():
            gone.append(n["label"])
            d["nodes"].pop(nid)
    if not gone:
        # not a live node — hide it from the index instead
        try:
            for n in build_graph()["nodes"]:
                if q in n["label"].lower() and n["id"] not in d["hidden"]:
                    d["hidden"].append(n["id"])
                    gone.append(n["label"])
        except Exception:
            pass
    save_json(NODES_FILE, d)
    return gone


def clear_live(what="live"):
    d = live_store()
    n = len(d["nodes"])
    if what == "all":
        d["nodes"], d["hidden"] = {}, []
    else:
        d["nodes"] = {}
    save_json(NODES_FILE, d)
    return n


# What the agent touched becomes a node, so the graph is a record of work.
def note_activity(tool, detail):
    detail = (detail or "").strip()
    try:
        if tool in ("Read", "Edit", "Write", "NotebookEdit") and detail:
            return add_live(Path(detail).name, "touched", detail, "tool", link=detail)
        if tool in ("WebSearch",) and detail:
            return add_live(detail[:44], "web", f"searched: {detail}", "tool")
        if tool in ("WebFetch",) and detail:
            host = re.sub(r"^https?://([^/]+).*$", r"\1", detail)
            return add_live(host, "web", detail, "tool")
        if tool == "Bash" and detail:
            m = re.search(r'tell application "([^"]+)"', detail)
            if m:
                return add_live(m.group(1), "app", detail[:160], "tool")
            m = re.search(r"mailctl\s+(\w+)", detail)
            if m:
                return add_live(f"mail: {m.group(1)}", "mail", detail[:160], "tool")
            cmd = detail.split()[0] if detail.split() else ""
            if cmd:
                return add_live(Path(cmd).name, "app", detail[:160], "tool")
    except Exception:
        pass
    return None


def brain_root():
    cfg = load_json(BRAIN_FILE, {})
    p = Path(cfg.get("root", str(ROOT))).expanduser()
    return p if p.exists() else ROOT


def build_graph(limit=900):
    """Walk the brain root and return {nodes, edges, categories, root}."""
    root = brain_root()
    nodes, edges, by_stem = {}, [], {}

    def add(nid, label, cat, size=1, path="", excerpt=""):
        if nid not in nodes:
            nodes[nid] = {"id": nid, "label": label[:52], "cat": cat,
                          "size": size, "path": path, "excerpt": excerpt}
        else:
            nodes[nid]["size"] += size
        return nodes[nid]

    # The system's own spine, so the graph is never empty on day one.
    add("jarvis", "JARVIS", "router", 7, excerpt="The agent itself. Everything hangs off this.")
    for key, c in CONNECTORS.items():
        add(f"c:{key}", c["name"], "tool", 3,
            excerpt=f"{c['meta']} — grants {', '.join(c['tools'])}")
        edges.append(("jarvis", f"c:{key}"))
    add("memory", "Memory", "concept", 4, path=str(MEMORY_FILE),
        excerpt="Long-term notes Jarvis keeps between sessions.")
    edges.append(("jarvis", "memory"))

    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR and not d.startswith(".")]
        if len(files) > limit:
            break
        for fn in filenames:
            if fn.startswith("."):
                continue
            ext = Path(fn).suffix.lower()
            if ext in TEXT_EXT or ext in CODE_EXT:
                files.append(Path(dirpath) / fn)

    for fp in files[:limit]:
        try:
            rel = fp.relative_to(root)
        except ValueError:
            continue
        stem = fp.stem
        ext = fp.suffix.lower()
        nid = "f:" + str(rel)
        is_text = ext in TEXT_EXT
        cat = "note" if is_text else "file"

        body = ""
        try:
            if fp.stat().st_size < 400_000:
                body = fp.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            pass

        first = ""
        for ln in body.splitlines():
            ln = ln.strip().lstrip("#").strip()
            if len(ln) > 12:
                first = ln[:180]
                break

        add(nid, stem, cat, 1 + min(len(body) // 4000, 5), str(fp), first)
        by_stem.setdefault(stem.lower(), nid)

        # folder containment
        if rel.parent != Path("."):
            fid = "d:" + str(rel.parent)
            add(fid, rel.parent.name, "folder", 2, str(fp.parent))
            edges.append((fid, nid))
            edges.append(("jarvis", fid))
        else:
            edges.append(("jarvis", nid))

        if not body:
            continue

        if is_text:
            for h in HEADING.findall(body)[:6]:
                h = h.strip()
                cid = "h:" + h.lower()[:40]
                add(cid, h, "concept", 1, str(fp))
                edges.append((nid, cid))
            for w in set(WIKILINK.findall(body))[:30] if False else list(set(WIKILINK.findall(body)))[:30]:
                edges.append((nid, "w:" + w.strip().lower()))
                add("w:" + w.strip().lower(), w.strip(), "note", 1)
            for m in list(set(MDLINK.findall(body)))[:30]:
                tgt = by_stem.get(Path(m).stem.lower())
                if tgt:
                    edges.append((nid, tgt))
        else:
            for imp in list(set(IMPORTS.findall(body)))[:12]:
                base = Path(imp).stem.lower()
                if base and base != stem.lower():
                    sid = "s:" + base
                    add(sid, Path(imp).name, "skill", 1)
                    edges.append((nid, sid))

    # resolve wikilink stubs onto real files where the names match
    remap = {}
    for nid in list(nodes):
        if nid.startswith("w:"):
            target = by_stem.get(nid[2:])
            if target:
                remap[nid] = target
                nodes.pop(nid, None)

    seen, clean = set(), []
    for s, t in edges:
        s, t = remap.get(s, s), remap.get(t, t)
        if s == t or s not in nodes or t not in nodes:
            continue
        key = (s, t) if s < t else (t, s)
        if key in seen:
            continue
        seen.add(key)
        clean.append({"s": s, "t": t})

    # live layer, merged last so it always survives a re-index
    store = live_store()
    for n in store["nodes"].values():
        nodes[n["id"]] = {"id": n["id"], "label": n["label"], "cat": n["cat"],
                          "size": 2 + min(n.get("hits", 1), 6), "path": n.get("link") or "",
                          "excerpt": n.get("note", ""), "live": True,
                          "seen": n.get("seen", 0)}
        clean.append({"s": "jarvis", "t": n["id"]})
        # if it names a file we already indexed, bind it to that node
        link = n.get("link")
        if link:
            stem = Path(link).stem.lower()
            tgt = by_stem.get(stem)
            if tgt and tgt != n["id"]:
                clean.append({"s": n["id"], "t": tgt})

    hid = set(store["hidden"])
    if hid:
        nodes = {k: v for k, v in nodes.items() if k not in hid}
        clean = [e for e in clean if e["s"] not in hid and e["t"] not in hid]

    clean = [e for e in clean if e["s"] in nodes and e["t"] in nodes]

    deg = {}
    for e in clean:
        deg[e["s"]] = deg.get(e["s"], 0) + 1
        deg[e["t"]] = deg.get(e["t"], 0) + 1
    for nid, n in nodes.items():
        n["deg"] = deg.get(nid, 0)
        n["size"] = min(n["size"] + deg.get(nid, 0) * 0.4, 14)

    counts = {}
    for n in nodes.values():
        counts[n["cat"]] = counts.get(n["cat"], 0) + 1

    hubs = sorted(nodes.values(), key=lambda n: -n["deg"])[:9]

    return {
        "root": str(root),
        "nodes": list(nodes.values()),
        "edges": clean,
        "categories": [
            {"id": k, "label": v["label"], "color": v["color"], "n": counts.get(k, 0)}
            for k, v in CATEGORIES.items() if counts.get(k, 0)
        ],
        "hubs": [{"id": h["id"], "label": h["label"], "n": h["deg"], "cat": h["cat"]} for h in hubs],
    }


def load_json(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def save_json(path, data):
    try:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"  ! could not save {path.name}: {e}", file=sys.stderr)


def enabled_connectors():
    return [k for k in load_json(CONF_FILE, DEFAULT_ON[:]) if k in CONNECTORS]


def allowed_tools():
    tools = []
    for key in enabled_connectors():
        for t in CONNECTORS.get(key, {}).get("tools", []):
            if t not in tools:
                tools.append(t)
    return tools


def session_id():
    data = load_json(SESSION_FILE, {})
    sid, started = data.get("id"), data.get("turns", 0)
    if not sid:
        sid = str(uuid.uuid4())
        save_json(SESSION_FILE, {"id": sid, "turns": 0})
        return sid, 0
    return sid, started


def new_session():
    sid = str(uuid.uuid4())
    save_json(SESSION_FILE, {"id": sid, "turns": 0})
    return sid


def session_exists(sid):
    """Claude Code prunes old transcripts; resuming a pruned one fails outright."""
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return any((home / "projects").glob(f"*/{sid}.jsonl"))


def bump_session():
    data = load_json(SESSION_FILE, {})
    data["turns"] = data.get("turns", 0) + 1
    save_json(SESSION_FILE, data)


def clean_env():
    """Don't let this process's Claude Code session leak into the child."""
    env = os.environ.copy()
    for k in list(env):
        if k.startswith("CLAUDE_CODE_") or k in ("CLAUDECODE", "CLAUDE_AGENT"):
            env.pop(k, None)
    return env


# ---------------------------------------------------------------- the brain

# ---- node commands ------------------------------------------------------
NODE_ADD = re.compile(
    r"^\W*(?:jarvis[,\s]*)?(?:please\s+)?"
    r"(?:add|create|make|pin|drop|put|new)\b[^a-z]{0,6}"
    r"(?:a\s+|the\s+)?(?:new\s+)?node\b"
    r"(?:\s+(?:for|called|named|about|on|:|-))?\s+(.{1,60}?)\s*$", re.I)
NODE_DEL = re.compile(
    r"^\W*(?:jarvis[,\s]*)?(?:please\s+)?"
    r"(?:remove|delete|drop|forget|kill|unpin|get rid of)\b[^a-z]{0,6}"
    r"(?:the\s+|a\s+)?node\b"
    r"(?:\s+(?:for|called|named|about|related to|on|with|:|-))?\s+(.{1,60}?)\s*$", re.I)
NODE_CLEAR = re.compile(
    r"^\W*(?:jarvis[,\s]*)?(?:please\s+)?"
    r"(?:clear|wipe|reset|remove all|delete all|clean)\b[^a-z]{0,6}"
    r"(?:the\s+)?(all\s+)?nodes?\b.{0,20}$", re.I)


def parse_node_command(text):
    t = (text or "").strip()
    if not t or len(t) > 140:
        return None
    if NODE_CLEAR.match(t):
        return ("clear", "all" if re.search(r"\beverything|all the\b", t, re.I) else "live")
    m = NODE_DEL.match(t)
    if m:
        return ("remove", m.group(1).strip(" .,!?\"'"))
    m = NODE_ADD.match(t)
    if m:
        return ("add", m.group(1).strip(" .,!?\"'"))
    return None


def handle_node_command(text, out: queue.Queue):
    cmd = parse_node_command(text)
    if not cmd:
        return False
    action, arg = cmd

    if action == "add":
        n = add_live(arg, "pin", "added by voice", "voice")
        reply = f"Pinned {n['label']} to the graph."
        out.put(("log", {"kind": "ok", "message": f"Node <b>+ {n['label']}</b>"}))
    elif action == "remove":
        gone = remove_live(arg)
        if not gone:
            reply = f"Nothing on the graph matches {arg}."
        elif len(gone) == 1:
            reply = f"Removed {gone[0]}."
        else:
            reply = f"Removed {len(gone)} nodes matching {arg}."
        out.put(("log", {"kind": "ok" if gone else "sys",
                         "message": f"Node <b>- {arg}</b> ({len(gone)} removed)"}))
    else:
        n = clear_live(arg)
        reply = (f"Cleared {n} live node{'' if n == 1 else 's'}. "
                 "Your indexed files are untouched.")
        out.put(("log", {"kind": "ok", "message": f"Cleared <b>{n}</b> live nodes"}))

    out.put(("graph", {"reload": True}))
    out.put(("final", {"text": reply, "seconds": 0.0, "local": True}))
    out.put(("done", {}))
    return True


WA_SEND_VERB = re.compile(r"\bsend\b", re.I)
WA_GATE = re.compile(r"\bwhatsapp\b|\bgroup\b", re.I)
WA_SAYING = re.compile(
    r"\bsaying\s+(?P<msg>.+?)\s+(?:to|on|in)\s+(?:the\s+|a\s+)?(?:group\s+)?"
    r"(?:called\s+)?(?P<name>[A-Za-z0-9][\w' -]{1,40}?)\s*(?:group)?\s*"
    r"(?:on\s+whatsapp)?[.!?]*$", re.I)
WA_LITERAL = re.compile(
    r"\bsend\s+(?:a\s+|the\s+)?(?P<msg>test\s+message|message)\b\s+"
    r"(?:to|on|in)\s+(?:the\s+|a\s+)?(?:group\s+)?(?:called\s+)?"
    r"(?P<name>[A-Za-z0-9][\w' -]{1,40}?)\s*(?:group)?\s*[.!?]*$", re.I)


def parse_whatsapp_send(text):
    """Return (name, message) if this clearly asks to send a WhatsApp message.

    Deliberately narrow: requires "send" plus either the word "whatsapp" or
    "group", so it only fires on unambiguous voice commands and never
    hijacks an ordinary question that happens to mention a chat.
    """
    t = (text or "").strip()
    if not t or len(t) > 220 or not WA_SEND_VERB.search(t) or not WA_GATE.search(t):
        return None
    m = WA_SAYING.search(t)
    if m:
        msg = m.group("msg").strip(" .,!?\"'“”")
        name = m.group("name").strip(" .,!?\"'“”")
        if msg and name:
            return name, msg
    m = WA_LITERAL.search(t)
    if m:
        name = m.group("name").strip(" .,!?\"'“”")
        msg = "test message" if "test" in m.group("msg").lower() else m.group("msg")
        if name:
            return name, msg
    return None


def handle_whatsapp_command(text, out: queue.Queue):
    wa = parse_whatsapp_send(text)
    if not wa:
        return False
    if "whatsappsend" not in enabled_connectors():
        return False          # let the brain explain it's turned off, as normal
    name, msg = wa
    try:
        r = subprocess.run(["./chromectl", "wa", "send", name, msg], cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        data = json.loads(r.stdout) if r.stdout.strip() else {"error": "no output"}
    except Exception as e:
        data = {"error": str(e)}

    if data.get("ok"):
        reply = f"Sent to {name} on WhatsApp: “{msg}”."
        out.put(("log", {"kind": "ok", "message": f"WhatsApp → <b>{name}</b> (local command)"}))
    else:
        reply = f"Couldn't send that on WhatsApp — {data.get('error', 'unknown error')}."
        out.put(("log", {"kind": "err", "message": f"WhatsApp send failed: {data.get('error', '')}"}))
    out.put(("final", {"text": reply, "seconds": 0.0, "local": True}))
    out.put(("done", {}))
    return True


KOKORO_VOICE = re.compile(r"^[ab][fm]_[a-z]+$")
ENGINE_CMD = re.compile(
    r"^\W*(?:jarvis[,\s]*)?(?:please\s+)?(?:can you\s+)?"
    r"(?:switch|change|set|use|go|flip|move)\b.{0,30}?\b(piper|kokoro)\b.{0,20}$", re.I)


def parse_engine_command(text):
    m = ENGINE_CMD.match((text or "").strip())
    return m.group(1).lower() if m and len(text) < 90 else None


def handle_local_command(text, out: queue.Queue):
    """Commands Jarvis answers itself, with no round trip to the model."""
    if handle_node_command(text, out):
        return True

    if handle_whatsapp_command(text, out):
        return True

    eng = parse_engine_command(text)
    if eng:
        e = ENGINES[eng]
        if current_engine() == eng:
            reply = f"Already using {e['say']}."
        else:
            set_tts_conf(engine=eng)
            reply = f"Switched to {e['say']} — {e['note']}."
        out.put(("engine", {"engine": eng}))
        out.put(("log", {"kind": "ok", "message": f"Speech engine → <b>{e['say']}</b>"}))
        out.put(("final", {"text": reply, "seconds": 0.0, "local": True}))
        out.put(("done", {}))
        return True

    vname = parse_voice_command(text)
    if vname and KOKORO_VOICE.match(vname):
        set_tts_conf(engine="kokoro", kokoro_voice=vname)
        out.put(("engine", {"engine": "kokoro", "voice": vname}))
        out.put(("log", {"kind": "ok", "message": f"Voice → <b>{vname}</b> (Kokoro)"}))
        out.put(("final", {"text": f"Voice changed to {vname.split('_', 1)[1].title()}.",
                           "seconds": 0.0, "local": True}))
        out.put(("done", {}))
        return True
    if vname:
        if vname.startswith("en_"):
            set_tts_conf(engine="piper")
        global VOICE
        if current_voice().lower() == vname.lower():
            reply = f"Already speaking as {vname}."
        else:
            set_voice(vname)
            VOICE = vname
            note = VOICES.get(vname.lower(), {}).get("note", "")
            reply = f"Voice changed to {vname}." + (f" {note}." if note else "")
        out.put(("voice", {"name": vname}))
        out.put(("log", {"kind": "ok", "message": f"Voice → <b>{vname}</b>"}))
        out.put(("final", {"text": reply, "seconds": 0.0, "local": True}))
        out.put(("done", {}))
        return True

    key = parse_model_command(text)
    if not key:
        return False

    global MODEL
    brain = BRAINS[key]
    if MODEL == brain["id"]:
        reply = f"Already running on {brain['say']}."
    else:
        was = BRAINS.get(MODEL, {}).get("say", MODEL)
        MODEL = brain["id"]
        set_model(brain["id"])
        reply = f"Brain switched to {brain['say']} — {brain['note']}. Was {was}."
        out.put(("model", {"id": brain["id"], "say": brain["say"]}))
    out.put(("log", {"kind": "ok", "message": f"Brain → <b>{brain['say']}</b> (local command)"}))
    out.put(("final", {"text": reply, "seconds": 0.0, "local": True}))
    out.put(("done", {}))
    return True


# ------------------------------------------------------------------ fillers
# Dead air is the worst part of a voice loop. If the brain is still thinking
# after a couple of seconds, say something — and say something RELEVANT when
# we know which tool it reached for.

FILLERS = {
    "start":   ["One moment.", "Let me check.", "Just a second.",
                "Hmm, let me see.", "Working on it.", "Right, checking."],
    "long":    ["Still working on it.", "Bear with me.", "Nearly there.",
                "This one's taking a minute."],
    "mail":    ["Checking your mail.", "Looking through your inbox.",
                "Going through your email now."],
    "web":     ["Searching the web.", "Looking that up.", "Let me find that."],
    "files":   ["Reading through the files.", "Having a look at that.",
                "Checking the files."],
    "mac":     ["Talking to your Mac.", "Let me open that."],
    "shell":   ["Running that now."],
    "browser": ["Checking your tabs.", "Looking at the page.",
                "Having a look in Chrome."],
}


def filler_kind(tool, detail):
    d = (detail or "")
    if "mailctl" in d:
        return "mail"
    if "chromectl" in d:
        return "browser"
    if tool in ("WebSearch", "WebFetch"):
        return "web"
    if tool in ("Read", "Glob", "Grep", "Edit", "Write"):
        return "files"
    if "osascript" in d:
        return "mac"
    if tool == "Bash":
        return "shell"
    return None


class Filler:
    """Speaks at 2s, then occasionally, until the first real text arrives."""

    def __init__(self, out, enabled):
        self.out = out
        self.enabled = enabled
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.last = 0.0
        self.said = set()
        self.t0 = time.monotonic()
        self.thread = None

    def _speak(self, kind):
        if not self.enabled or self.done.is_set():
            return
        with self.lock:
            now = time.monotonic()
            if now - self.last < 5.5:          # never chatter
                return
            pool = [p for p in FILLERS.get(kind, []) if p not in self.said] \
                   or FILLERS.get(kind, [])
            if not pool:
                return
            phrase = pool[int(now * 1000) % len(pool)]
            self.said.add(phrase)
            self.last = now
        speak(phrase)
        self.out.put(("filler", {"text": phrase, "at": round(now - self.t0, 1)}))

    def start(self):
        def loop():
            # 2s: the brain is clearly thinking. Then a nudge now and then.
            for wait, kind in ((2.0, "start"), (16.0, "long"), (34.0, "long")):
                if self.done.wait(timeout=wait - (time.monotonic() - self.t0)
                                  if wait > (time.monotonic() - self.t0) else 0.01):
                    return
                self._speak(kind)
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        return self

    def on_tool(self, tool, detail):
        kind = filler_kind(tool, detail)
        if kind and (time.monotonic() - self.t0) > 1.2:
            self._speak(kind)

    def stop(self):
        self.done.set()


def run_claude(prompt, out: queue.Queue, stop: threading.Event, speak_on=True, retry=True):
    """Spawn `claude -p`, translate its NDJSON into UI events on `out`."""
    if retry and handle_local_command(prompt, out):
        return

    sid, turns = session_id()
    if turns > 0 and not session_exists(sid):
        sid, turns = new_session(), 0
        out.put(("log", {"kind": "sys", "message": "Previous conversation expired — started a new one"}))
    cmd = [
        CLAUDE, "-p", prompt,
        "--output-format", "stream-json",
        "--include-partial-messages",
        "--verbose",
        "--model", MODEL,
        "--append-system-prompt", PERSONA,
        # Capabilities change at runtime as switches are flipped, so the
        # system prompt must be re-rendered each turn. Left at the default
        # ("on") it is snapshotted on turn 1 and every later resume replays
        # a prompt that predates whatever was just switched on.
        "--system-prompt-snapshot", "off",
        "--permission-mode", "dontAsk",
    ]
    # First turn claims the id; every turn after resumes it, so the agent
    # remembers across restarts without us rebuilding a transcript.
    cmd += ["--resume", sid] if turns > 0 else ["--session-id", sid]

    tools = allowed_tools()
    if tools:
        cmd += ["--allowedTools"] + tools
    else:
        cmd += ["--allowedTools", ""]

    out.put(("status", {"phase": "spawn", "model": MODEL, "tools": tools,
                        "session": sid[:8], "turn": turns + 1}))
    filler = Filler(out, speak_on).start()

    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=clean_env(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
    except FileNotFoundError:
        out.put(("error", {"message": "claude CLI not found on PATH"}))
        out.put(("done", {}))
        return

    answer = []
    tags = ShowTags(out)
    lost = threading.Event()

    def pump_stderr():
        for line in proc.stderr:
            line = line.strip()
            if "No conversation found" in line:
                lost.set()
            if line:
                out.put(("log", {"kind": "err", "message": line[:240]}))

    threading.Thread(target=pump_stderr, daemon=True).start()

    try:
        for line in proc.stdout:
            if stop.is_set():
                proc.terminate()
                out.put(("log", {"kind": "sys", "message": "Stopped by you"}))
                break
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue

            kind = ev.get("type")

            if kind == "stream_event":
                e = ev.get("event", {})
                if e.get("type") == "content_block_delta":
                    d = e.get("delta", {})
                    if d.get("type") == "text_delta":
                        chunk = tags.feed(d.get("text", ""))
                        if not chunk:
                            continue
                        if not answer:
                            filler.stop()        # the reply is arriving
                        answer.append(chunk)
                        out.put(("delta", {"text": chunk}))
                    elif d.get("type") == "thinking_delta":
                        out.put(("status", {"phase": "thinking"}))

            elif kind == "system":
                sub = ev.get("subtype")
                if sub == "init":
                    out.put(("log", {"kind": "sys",
                                     "message": f"Session {ev.get('session_id','')[:8]} · "
                                                f"{len(ev.get('tools', []))} tools available"}))
                elif sub == "status":
                    out.put(("status", {"phase": ev.get("status", "")}))

            elif kind == "assistant":
                for block in ev.get("message", {}).get("content", []):
                    if block.get("type") == "tool_use":
                        name = block.get("name", "tool")
                        inp = block.get("input", {})
                        hint = (inp.get("command") or inp.get("query")
                                or inp.get("url") or inp.get("file_path")
                                or inp.get("pattern") or "")
                        out.put(("tool", {"name": name, "detail": str(hint)[:300],
                                          "id": block.get("id")}))
                        filler.on_tool(name, str(hint))
                        made = note_activity(name, str(hint))
                        if made:
                            out.put(("node", {"action": "add", "label": made["label"],
                                              "cat": made["cat"]}))

            elif kind == "user":
                for block in ev.get("message", {}).get("content", []):
                    if block.get("type") == "tool_result":
                        body = block.get("content")
                        if isinstance(body, list):
                            body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                        n = len(str(body or ""))
                        out.put(("log", {"kind": "ok", "message": f"Tool returned {n} chars"}))
                        out.put(("toolresult", {"id": block.get("tool_use_id"),
                                                "text": str(body or "")[:6000],
                                                "error": bool(block.get("is_error"))}))

            elif kind == "rate_limit_event":
                info = ev.get("rate_limit_info", {})
                out.put(("limit", {
                    "status": info.get("status"),
                    "window": info.get("rateLimitType"),
                    "resets": info.get("resetsAt"),
                }))

            elif kind == "result":
                usage = ev.get("usage", {}) or {}
                out.put(("result", {
                    "ms": ev.get("duration_api_ms") or int((time.monotonic() - t0) * 1000),
                    "cost": ev.get("total_cost_usd"),
                    "in": usage.get("input_tokens", 0),
                    "out": usage.get("output_tokens", 0),
                    "cache_read": usage.get("cache_read_input_tokens", 0),
                    "stop": ev.get("stop_reason"),
                }))

        proc.wait(timeout=10)
    except Exception as e:
        out.put(("error", {"message": f"{type(e).__name__}: {e}"}))
    finally:
        try:
            proc.kill()
        except Exception:
            pass

    filler.stop()
    answer.append(tags.flush())
    text = "".join(answer).strip()
    if not text and lost.is_set() and retry:
        new_session()
        out.put(("log", {"kind": "sys", "message": "Conversation not found — retrying in a new one"}))
        return run_claude(prompt, out, stop, speak_on, retry=False)
    if text:
        bump_session()
    out.put(("final", {"text": text, "seconds": round(time.monotonic() - t0, 1)}))
    out.put(("done", {}))


# ------------------------------------------------------------------ speech

_say_proc = None
_say_lock = threading.Lock()
_say_gen = 0          # bumped on every new utterance and on hush; stale workers bail

# ttsd serves two local neural engines (see ttsd.py). Piper is near-instant;
# Kokoro sounds more natural but takes ~0.5s a sentence, so it is spoken
# sentence by sentence: the first one plays while the next is synthesised.
# The OS voice stays as the fallback when ttsd is not up.
TTS_PORT = 8789
TTSD = ROOT / "ttsd.py"
VENV_PY = STATE / "tts-venv" / ("Scripts/python.exe" if IS_WIN else "bin/python")
ENGINE_FILE = STATE / "engine.json"
ENGINES = {
    "piper":  {"say": "Piper",  "note": "fastest, a little robotic"},
    "kokoro": {"say": "Kokoro", "note": "most natural, half a second slower"},
}
KOKORO_DEFAULT = "bm_george"
_tts_proc = None


def voice_label(name):
    """bm_george -> George, en_GB-alan-medium -> Alan, Daniel -> Daniel."""
    if KOKORO_VOICE.match(name):
        return name.split("_", 1)[1].title()
    if name.startswith("en_") and "-" in name:
        return name.split("-")[1].replace("_", " ").title()
    return name


def tts_conf():
    return {"engine": "piper", "kokoro_voice": KOKORO_DEFAULT, **load_json(ENGINE_FILE, {})}


def set_tts_conf(**kw):
    save_json(ENGINE_FILE, {**tts_conf(), **kw})


def current_engine():
    e = tts_conf()["engine"]
    return e if e in ENGINES else "piper"


def start_tts():
    global _tts_proc
    if not (VENV_PY.exists() and TTSD.exists()):
        return False
    models = STATE / "models"
    if not (list(models.glob("*.onnx.json")) or (models / "kokoro.onnx").exists()):
        return False
    args = [str(VENV_PY), str(TTSD)] + (["--warm", "kokoro"] if current_engine() == "kokoro" else [])
    try:
        _tts_proc = subprocess.Popen(args, cwd=str(ROOT),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        return False
    import socket
    for _ in range(120):
        time.sleep(0.25)
        if _tts_proc.poll() is not None:
            return False
        with socket.socket() as sk:
            sk.settimeout(0.2)
            if sk.connect_ex(("127.0.0.1", TTS_PORT)) == 0:
                return True
    return False


def tts_up():
    return bool(_tts_proc) and _tts_proc.poll() is None


_voices_cache = {"at": 0, "data": {"piper": [], "kokoro": []}}


def tts_voices():
    """{"piper": [...], "kokoro": [...]} — cached briefly, it's asked for a lot."""
    if not tts_up():
        return {"piper": [], "kokoro": []}
    if time.monotonic() - _voices_cache["at"] < 30:
        return _voices_cache["data"]
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{TTS_PORT}/voices", timeout=5) as r:
            data = json.load(r)
        _voices_cache.update(at=time.monotonic(), data=data)
        return data
    except Exception:
        return _voices_cache["data"]


def piper_voices():
    return tts_voices().get("piper", [])


def tts_wav(text, engine, voice):
    import urllib.request
    body = json.dumps({"text": text, "engine": engine, "voice": voice}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{TTS_PORT}/say", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.read()
    except Exception:
        return None


def sentences(text):
    """Split for streaming. The first chunk is kept short so speech starts
    fast; later ones are glued into longer pieces, synthesised while the
    previous one plays."""
    parts = [p for p in re.split(r"(?<=[.!?;:])\s+", text) if p.strip()]
    if not parts:
        return [text]
    head, rest = parts[0], parts[1:]
    if len(head) > 70 and "," in head[15:]:     # long opener: break at a comma
        cut = head.index(",", 15) + 1
        head, rest = head[:cut], [head[cut:].strip()] + rest
    out = [head]
    for p in rest:
        if len(out) > 1 and len(out[-1]) < 40:
            out[-1] += " " + p
        else:
            out.append(p)
    return out


def neural_say(text, engine, voice):
    """Synthesise and play through ttsd. False if ttsd can't do it at all."""
    global _say_gen, _say_proc
    if not tts_up():
        return False
    chunks = sentences(text) if engine == "kokoro" else [text]
    with _say_lock:
        _say_gen += 1
        gen = _say_gen
        if _say_proc and _say_proc.poll() is None:
            _say_proc.terminate()
    first = tts_wav(chunks[0], engine, voice)
    if first is None:
        return False

    def run(wav):
        global _say_proc
        tmp = STATE / "tmp"
        tmp.mkdir(exist_ok=True)
        for i in range(len(chunks)):
            # alternate files: Windows locks the one that is still playing
            f = tmp / f"say-{i % 2}.wav"
            with _say_lock:
                if gen != _say_gen:
                    return
                try:
                    f.write_bytes(wav)
                    _say_proc = play_wav(f)
                except OSError:
                    return
                proc = _say_proc
            if not proc:
                return
            nxt = tts_wav(chunks[i + 1], engine, voice) if i + 1 < len(chunks) else None
            proc.wait()
            if nxt is None:
                return
            wav = nxt

    threading.Thread(target=run, args=(first,), daemon=True).start()
    return True


def play_wav(f):
    """Start playing a wav file; returns the player process, or None."""
    if IS_MAC:
        cmd = ["afplay", str(f)]
    elif IS_WIN:
        cmd = ["powershell", "-NoProfile", "-Command",
               "(New-Object Media.SoundPlayer $env:JARVIS_WAV).PlaySync()"]
    else:
        player = shutil.which("paplay") or shutil.which("aplay") or shutil.which("ffplay")
        if not player:
            return None
        cmd = [player, str(f)] + (["-nodisp", "-autoexit"] if player.endswith("ffplay") else [])
    return subprocess.Popen(cmd, env={**os.environ, "JARVIS_WAV": str(f)},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def system_say_cmd(voice):
    """The OS's built-in speech, used when Piper is not available."""
    if IS_MAC:
        return lambda t: ["say", "-v", voice, "-r", "190", t]
    if IS_WIN:
        # text goes through the environment so no quoting can break it
        return lambda t: ["powershell", "-NoProfile", "-Command",
                          "Add-Type -AssemblyName System.Speech; "
                          "(New-Object System.Speech.Synthesis.SpeechSynthesizer)"
                          ".Speak($env:JARVIS_TEXT)"]
    tool = shutil.which("espeak-ng") or shutil.which("espeak") or shutil.which("spd-say")
    return (lambda t: [tool, t]) if tool else None


def system_say_ready():
    return system_say_cmd(DEFAULT_VOICE) is not None and (
        not IS_MAC or bool(shutil.which("say")))


def speak(text):
    global _say_proc, _say_gen
    clean = re.sub(r"[*_`#\[\]()]", "", text).strip()[:1500]
    if not clean:
        return
    v = current_voice()
    engine = current_engine()
    if engine == "kokoro" and neural_say(clean, "kokoro", tts_conf()["kokoro_voice"]):
        return
    if v.startswith("en_") and neural_say(clean, "piper", v):
        return
    make = system_say_cmd(v if not v.startswith("en_") else "Daniel")
    if not make:
        return
    with _say_lock:
        _say_gen += 1
        if _say_proc and _say_proc.poll() is None:
            _say_proc.terminate()
        try:
            _say_proc = subprocess.Popen(
                make(clean), env={**os.environ, "JARVIS_TEXT": clean},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            pass


def hush():
    global _say_proc, _say_gen
    with _say_lock:
        _say_gen += 1
        if _say_proc and _say_proc.poll() is None:
            _say_proc.terminate()


# ------------------------------------------------------------- listening
# Transcription happens on this machine. whisper.cpp + a local model: the
# audio never leaves the laptop. (Chrome's built-in SpeechRecognition does
# NOT work this way -- it streams your microphone to Google.)

MODELS = STATE / "models"
# Prefer our own arm64+Metal build: the Homebrew binary is an x86_64 build
# running under Rosetta with no GPU, ~23x slower on this machine.
# On Windows, setup.ps1 drops the prebuilt release binaries into ./bin.
_LOCAL_BINS = [ROOT / "build" / "whisper" / "bld" / "bin",
               ROOT / "build" / "whisper" / "bld" / "bin" / "Release",
               ROOT / "bin"]


def find_bin(name):
    for d in _LOCAL_BINS:
        if (d / (name + EXE)).exists():
            return str(d / (name + EXE))
    return shutil.which(name) or str(Path("/usr/local/bin") / name)


WHISPER = find_bin("whisper-cli")
WHISPER_SRV = find_bin("whisper-server")
FFMPEG = find_bin("ffmpeg")
STT_PORT = 8788
_stt_proc = None


def whisper_model():
    for name in ("ggml-small.en.bin", "ggml-base.en.bin", "ggml-tiny.en.bin"):
        p = MODELS / name
        if p.exists():
            return p
    hits = sorted(MODELS.glob("ggml-*.bin"))
    return hits[0] if hits else None


def stt_ready():
    return bool(shutil.which(WHISPER) or Path(WHISPER).exists()) and whisper_model() is not None


def start_stt_server():
    """Keep the whisper model resident — reloading 141MB per utterance costs
    about 6 seconds of the 7 it takes to transcribe a short command."""
    global _stt_proc
    model = whisper_model()
    if not model or not Path(WHISPER_SRV).exists():
        return False
    try:
        _stt_proc = subprocess.Popen(
            [WHISPER_SRV, "-m", str(model), "--port", str(STT_PORT),
             "--host", "127.0.0.1", "-t", "6", "-l", "en", "--no-timestamps"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return False
    # wait for the port to answer
    import socket
    for _ in range(60):
        time.sleep(0.25)
        if _stt_proc.poll() is not None:
            return False
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", STT_PORT)) == 0:
                return True
    return False


def stt_via_server(wav_path):
    """POST the wav to the resident whisper-server; None if it isn't up."""
    if not _stt_proc or _stt_proc.poll() is not None:
        return None
    import urllib.request
    boundary = "----jarvis" + uuid.uuid4().hex[:12]
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode()
        + wav_path.read_bytes()
        + f"\r\n--{boundary}\r\n"
          f'Content-Disposition: form-data; name="response_format"\r\n\r\ntext\r\n'
          f"--{boundary}--\r\n".encode()
    )
    req = urllib.request.Request(
        f"http://127.0.0.1:{STT_PORT}/inference", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read().decode(errors="ignore").strip()
    except Exception:
        return None


def transcribe(audio_bytes, suffix=".webm"):
    """Browser audio blob -> 16 kHz mono wav -> whisper.cpp -> text."""
    model = whisper_model()
    if not model:
        return "", "no local model in state/models"

    tmp = STATE / "tmp"
    tmp.mkdir(exist_ok=True)
    raw = tmp / f"in{suffix}"
    wav = tmp / "in.wav"
    raw.write_bytes(audio_bytes)

    try:
        subprocess.run(
            [FFMPEG, "-y", "-i", str(raw), "-ar", "16000", "-ac", "1", "-f", "wav", str(wav)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )
    except FileNotFoundError:
        return "", "ffmpeg not installed"
    except Exception as e:
        return "", f"audio convert failed: {type(e).__name__}"

    raw_text = None
    try:
        raw_text = stt_via_server(wav)          # resident model: fast path
        if raw_text is None:                    # fall back to a cold process
            out = subprocess.run(
                [WHISPER, "-m", str(model), "-f", str(wav),
                 "--no-timestamps", "--no-prints", "-t", "6", "-l", "en"],
                capture_output=True, text=True, timeout=180,
            )
            raw_text = out.stdout
    except Exception as e:
        return "", f"whisper failed: {type(e).__name__}"
    finally:
        for f in (raw, wav):
            try:
                f.unlink()
            except Exception:
                pass

    text = " ".join(
        ln.strip() for ln in (raw_text or "").splitlines()
        if ln.strip() and not ln.startswith("[") and "load_backend" not in ln
    ).strip()
    # whisper marks non-speech with bracketed tags
    text = re.sub(r"\[(BLANK_AUDIO|SILENCE|MUSIC|INAUDIBLE)[^\]]*\]", "", text, flags=re.I).strip()
    return text, None


# ------------------------------------------------------------------ visuals
# Photos for the holographic windows: Wikipedia for a summary and lead image,
# Wikimedia Commons for more photos. Both are free and need no key.

_visual_cache = {}
WIKI_UA = {"User-Agent": "Jarvis/1.0 (https://github.com/jayjoshi-dev/jarvis)"}


def _wm(host, params):
    import urllib.parse
    import urllib.request
    q = urllib.parse.urlencode({"action": "query", "format": "json", "formatversion": "2", **params})
    req = urllib.request.Request(f"https://{host}/w/api.php?{q}", headers=WIKI_UA)
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.load(r).get("query", {}).get("pages", [])
    except Exception:
        return []


def visual(q):
    q = q.strip()[:80]
    if q.lower() in _visual_cache:
        return _visual_cache[q.lower()]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as ex:
        wf = ex.submit(_wm, "en.wikipedia.org", {
            "generator": "search", "gsrsearch": q, "gsrlimit": "8",
            "prop": "pageimages|extracts|info|pageprops", "inprop": "url", "piprop": "thumbnail",
            "pithumbsize": "800", "exintro": "1", "explaintext": "1", "exsentences": "3",
            "ppprop": "disambiguation"})
        cf = ex.submit(_wm, "commons.wikimedia.org", {
            "generator": "search", "gsrsearch": f"{q} filetype:bitmap", "gsrnamespace": "6",
            "gsrlimit": "12", "prop": "imageinfo", "iiprop": "url", "iiurlwidth": "480"})
        wiki, commons = wf.result(), cf.result()
    # search ranking alone can be odd ("northern lights" -> Cairngorms), so
    # prefer articles whose title or summary actually contains the topic
    ql = q.lower()

    def score(p):
        t, ex = p.get("title", "").lower(), p.get("extract", "").lower()
        s = 4 * (t == ql) + 3 * (ql in ex[:400])
        return (-s, p.get("index", 99))
    wiki = [p for p in sorted(wiki, key=score)
            if "disambiguation" not in p.get("pageprops", {})
            and "disambiguation" not in p.get("title", "").lower()]
    # an article titled exactly like the topic beats whatever search ranks first
    exact = _wm("en.wikipedia.org", {
        "titles": q, "redirects": "1", "prop": "pageimages|extracts|info|pageprops",
        "inprop": "url", "piprop": "thumbnail", "pithumbsize": "800", "exintro": "1",
        "explaintext": "1", "exsentences": "3", "ppprop": "disambiguation"})
    exact = [p for p in exact if not p.get("missing") and "disambiguation" not in p.get("pageprops", {})]
    if exact:
        wiki = exact + [p for p in wiki if p.get("title") != exact[0].get("title")]
    photos = []
    lead = wiki[0] if wiki else {}
    if lead.get("thumbnail"):
        photos.append({"title": lead["title"], "thumb": lead["thumbnail"]["source"],
                       "page": lead.get("fullurl")})
    # the article's own gallery, in page order; Commons search fills in
    if lead:
        import urllib.parse
        import urllib.request
        url = ("https://en.wikipedia.org/api/rest_v1/page/media-list/"
               + urllib.parse.quote(lead["title"].replace(" ", "_"), safe=""))
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=WIKI_UA), timeout=8) as r:
                items = json.load(r).get("items", [])
        except Exception:
            items = []
        for it in items:
            src = (it.get("srcset") or [{}])[0].get("src", "")
            name = it.get("title", "")
            if (it.get("type") != "image" or not it.get("showInGallery") or not src
                    or name.lower().endswith(".svg")
                    or re.search(r"location|distribution|range|map\b|locator", name, re.I)):
                continue
            photos.append({"title": re.sub(r"^File:|\.\w+$", "", name).replace("_", " "),
                           "thumb": "https:" + src if src.startswith("//") else src,
                           "page": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(name)})
    for p in commons if len(photos) < 9 else []:
        ii = (p.get("imageinfo") or [{}])[0]
        if ii.get("thumburl"):
            title = re.sub(r"^File:|\.\w+$", "", p.get("title", "")).replace("_", " ")
            photos.append({"title": title, "thumb": ii["thumburl"],
                           "page": ii.get("descriptionurl")})
    data = {"q": q, "title": lead.get("title", q), "extract": lead.get("extract", ""),
            "url": lead.get("fullurl"), "photos": photos[:12]}
    if photos or lead:
        _visual_cache[q.lower()] = data
    return data


# -------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Jarvis"

    def log_message(self, fmt, *args):
        pass  # the HUD is the log

    # -- helpers ----------------------------------------------------------
    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json; charset=utf-8")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            return {}

    # -- routes -----------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?")[0]

        if path in ("/", "/index.html"):
            f = UI / "index.html"
            if not f.exists():
                return self._send(404, b"ui/index.html missing")
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")

        if path == "/api/state":
            sid, turns = session_id()
            on = enabled_connectors()
            return self._json({
                "model": MODEL,
                "brains": [{"id": v["id"], "say": v["say"], "note": v["note"],
                            "on": v["id"] == MODEL} for v in BRAINS.values()],
                "voice": current_voice(),
                "voices": [{"name": v["name"], "note": v["note"],
                            "on": v["name"].lower() == current_voice().lower()}
                           for v in (VOICES.values() if IS_MAC else
                                     [{"name": pv, "note": "Piper, local"} for pv in piper_voices()])],
                "session": sid[:8],
                "turns": turns,
                "claude": bool(shutil.which("claude")),
                "say": system_say_ready(),
                "stt": stt_ready(),
                "stt_model": whisper_model().name if whisper_model() else None,
                "connectors": [
                    {"id": k, "name": v["name"], "meta": v["meta"],
                     "icon": v["icon"], "on": k in on}
                    for k, v in CONNECTORS.items()
                ],
            })

        if path == "/api/visual":
            import urllib.parse as up
            q = (up.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "").get("q") or [""])[0]
            if not q.strip():
                return self._json({"error": "no query"}, 400)
            return self._json(visual(q))

        if path == "/api/engine":
            conf, vs = tts_conf(), tts_voices()
            return self._json({
                "engine": current_engine(), "up": tts_up(),
                "engines": [{"id": k, **v, "ok": bool(vs.get(k))} for k, v in ENGINES.items()],
                "piper_voice": current_voice(), "kokoro_voice": conf["kokoro_voice"],
                "voices": vs,
            })

        if path == "/api/memory":
            return self._json({"text": MEMORY_FILE.read_text(encoding="utf-8") if MEMORY_FILE.exists() else ""})

        if path == "/api/graph":
            try:
                return self._json(build_graph())
            except Exception as e:
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        if path == "/api/node":
            import urllib.parse as up
            q = up.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            p = (q.get("path") or [""])[0]
            if not p:
                return self._json({"text": ""})
            try:
                fp = Path(p).resolve()
                fp.relative_to(brain_root().resolve())  # refuse anything outside the brain
                return self._json({"text": fp.read_text(encoding="utf-8", errors="ignore")[:6000]})
            except Exception:
                return self._json({"text": ""})

        return self._send(404, b"not found")

    def do_POST(self):
        path = self.path.split("?")[0]

        if path == "/api/connectors":
            body = self._body()
            key, on = body.get("id"), bool(body.get("on"))
            if key not in CONNECTORS:
                return self._json({"error": "unknown connector"}, 400)
            cur = enabled_connectors()
            if on and key not in cur:
                cur.append(key)
            elif not on and key in cur:
                cur.remove(key)
            save_json(CONF_FILE, cur)
            # belt and braces: mailctl checks this file itself, so a stale
            # tool allowlist can never result in mail actually going out
            armed = STATE / "mail_send.armed"
            if key == "mailsend":
                armed.touch() if on else armed.unlink(missing_ok=True)
            return self._json({"ok": True, "on": cur, "tools": allowed_tools()})

        if path == "/api/listen":
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return self._json({"error": "no audio"}, 400)
            blob = self.rfile.read(n)
            ctype = self.headers.get("X-Audio-Type", "")
            suffix = ".ogg" if "ogg" in ctype else ".mp4" if "mp4" in ctype else ".webm"
            t0 = time.monotonic()
            text, err = transcribe(blob, suffix)
            return self._json({
                "text": text, "error": err,
                "ms": int((time.monotonic() - t0) * 1000),
                "bytes": len(blob),
            })

        if path == "/api/say":
            speak(self._body().get("text", ""))
            return self._json({"ok": True})

        if path == "/api/hush":
            hush()
            return self._json({"ok": True})

        if path == "/api/node/add":
            b = self._body()
            n = add_live(b.get("label", ""), b.get("cat", "pin"), b.get("note", ""), "ui")
            return self._json({"ok": True, "node": n})

        if path == "/api/node/remove":
            gone = remove_live(self._body().get("label", ""))
            return self._json({"ok": True, "removed": gone})

        if path == "/api/node/clear":
            n = clear_live(self._body().get("what", "live"))
            return self._json({"ok": True, "cleared": n})

        if path == "/api/voice":
            global VOICE
            nm = (self._body().get("name") or "").strip()
            if not nm:
                return self._json({"error": "no voice given"}, 400)
            set_voice(nm); VOICE = nm
            speak(f"This is {nm}.")
            return self._json({"ok": True, "voice": nm})

        if path == "/api/engine":
            b = self._body()
            eng, voice = b.get("engine") or current_engine(), b.get("voice")
            if eng not in ENGINES:
                return self._json({"error": "unknown engine"}, 400)
            if eng == "kokoro":
                set_tts_conf(engine=eng, **({"kokoro_voice": voice} if voice else {}))
            else:
                set_tts_conf(engine=eng)
                if voice:
                    set_voice(voice)
            name = voice or (tts_conf()["kokoro_voice"] if eng == "kokoro" else current_voice())
            speak(f"This is {voice_label(name)}, on {ENGINES[eng]['say']}.")
            return self._json({"ok": True, "engine": eng})

        if path == "/api/model":
            global MODEL
            key = (self._body().get("id") or "").lower()
            if key not in BRAINS:
                return self._json({"error": "unknown model"}, 400)
            MODEL = BRAINS[key]["id"]
            set_model(MODEL)
            return self._json({"ok": True, "model": MODEL, "say": BRAINS[key]["say"]})

        if path == "/api/brain":
            p = Path(self._body().get("root", "")).expanduser()
            if not p.exists() or not p.is_dir():
                return self._json({"error": "no such folder"}, 400)
            save_json(BRAIN_FILE, {"root": str(p)})
            return self._json({"ok": True, "root": str(p)})

        if path == "/api/reset":
            sid = new_session()
            return self._json({"ok": True, "session": sid[:8]})

        if path == "/api/ask":
            b = self._body()
            return self._ask(b.get("text", "").strip(), b.get("speak", True))

        return self._send(404, b"not found")

    # -- the streaming one ------------------------------------------------
    def _ask(self, prompt, speak_on=True):
        if not prompt:
            return self._json({"error": "empty"}, 400)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

        q: queue.Queue = queue.Queue()
        stop = threading.Event()
        worker = threading.Thread(target=run_claude, args=(prompt, q, stop, speak_on), daemon=True)
        worker.start()

        try:
            while True:
                try:
                    kind, data = q.get(timeout=300)
                except queue.Empty:
                    break
                frame = f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode()
                self.wfile.write(frame)
                self.wfile.flush()
                if kind == "done":
                    break
        except (BrokenPipeError, ConnectionResetError):
            stop.set()  # browser hung up (Stop button) -- kill the child
        finally:
            stop.set()


def shutdown(*_):
    hush()
    for pr in (_stt_proc, _tts_proc):
        if pr and pr.poll() is None:
            pr.terminate()
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, shutdown)
    if hasattr(signal, "SIGHUP"):          # not on Windows
        signal.signal(signal.SIGHUP, shutdown)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles choke on box-drawing chars
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    if not shutil.which("claude"):
        print("! claude CLI not found on PATH — the brain will not start.", file=sys.stderr)
    if not MEMORY_FILE.exists():
        MEMORY_FILE.write_text(
            "# Jarvis memory\n\nFacts worth keeping between sessions. "
            "Jarvis may read and append here when Memory is switched on.\n",
            encoding="utf-8",
        )

    global MODEL
    MODEL = current_model()
    global VOICE
    VOICE = current_voice()
    sid, turns = session_id()
    warm = start_stt_server()
    piper = start_tts()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"""
  JARVIS — local
  ─────────────────────────────────────────────
  console   http://{HOST}:{PORT}
  brain     claude -p  ·  model: {MODEL}
  ears      {"whisper-server (warm)" if warm else "whisper-cli (cold)"} · {whisper_model().name if whisper_model() else "NO MODEL"}
  voice     {current_engine() + " (neural, local)" if piper else "system voice"}  ·  {tts_conf()["kokoro_voice"] if current_engine() == "kokoro" else current_voice()}
  session   {sid[:8]}  ({turns} turns so far)
  live      {', '.join(enabled_connectors()) or 'nothing'}

  ctrl-c to stop
""")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  shutting down\n")
        hush()
        for pr in (_stt_proc, _tts_proc):
            if pr and pr.poll() is None:
                pr.terminate()
        srv.shutdown()


if __name__ == "__main__":
    main()
