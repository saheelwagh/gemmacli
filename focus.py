#!/usr/bin/env python3
from __future__ import annotations
import argparse
import json
import os
import socket
import sqlite3
import textwrap
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path


APP_NAME = "Driftlog"
DB_PATH = Path(os.environ.get("DRIFTLOG_DB", Path.cwd() / ".driftlog.sqlite3"))
CONFIG_PATH = Path(os.environ.get("DRIFTLOG_CONFIG", Path.cwd() / ".driftlog.json"))


class C:
    reset = "\033[0m"
    bold = "\033[1m"
    dim = "\033[2m"
    red = "\033[31m"
    green = "\033[32m"
    yellow = "\033[33m"
    blue = "\033[34m"
    magenta = "\033[35m"
    cyan = "\033[36m"
    gray = "\033[90m"


DEFAULT_CONFIG = {
    "model": "gemma4:e4b",
    "ollama_url": "http://localhost:11434/api/generate",
    "best_focus_start": "09:00",
    "best_focus_end": "12:00",
    "long_session_minutes": 75,
    "gemma_timeout_seconds": 480,
    "gemma_num_predict": 50,
}


@dataclass
class Session:
    id: int
    started_at: str
    ended_at: str | None
    focus_rating: int | None
    summary: str | None


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def load_config() -> dict:
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as fh:
            saved = json.load(fh)
        return {**DEFAULT_CONFIG, **saved}
    return DEFAULT_CONFIG.copy()


def save_config(config: dict) -> None:
    with CONFIG_PATH.open("w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
        fh.write("\n")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        create table if not exists sessions (
            id integer primary key autoincrement,
            started_at text not null,
            ended_at text,
            focus_rating integer,
            summary text
        )
        """
    )
    conn.execute(
        """
        create table if not exists notes (
            id integer primary key autoincrement,
            session_id integer,
            kind text not null,
            body text not null,
            created_at text not null,
            foreign key(session_id) references sessions(id)
        )
        """
    )
    return conn


def panel(title: str, body: str, color: str = C.cyan) -> None:
    width = min(92, max(54, os.get_terminal_size().columns if os.isatty(1) else 72))
    line = "─" * (width - 2)
    print(f"{color}╭{line}╮{C.reset}")
    print(f"{color}│{C.reset} {C.bold}{title}{C.reset}".ljust(width + len(C.reset) + len(C.bold) * 2 + len(color)) + f"{color}│{C.reset}")
    print(f"{color}├{line}┤{C.reset}")
    for raw in body.splitlines() or [""]:
        wrapped = textwrap.wrap(raw, width=width - 4, replace_whitespace=False) or [""]
        for chunk in wrapped:
            print(f"{color}│{C.reset} {chunk.ljust(width - 4)} {color}│{C.reset}")
    print(f"{color}╰{line}╯{C.reset}")


def active_session(conn: sqlite3.Connection) -> Session | None:
    row = conn.execute(
        "select * from sessions where ended_at is null order by started_at desc limit 1"
    ).fetchone()
    if not row:
        return None
    return Session(row["id"], row["started_at"], row["ended_at"], row["focus_rating"], row["summary"])


def latest_sessions(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        "select * from sessions order by started_at desc limit ?", (limit,)
    ).fetchall()


def notes_for_session(conn: sqlite3.Connection, session_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "select * from notes where session_id = ? order by created_at", (session_id,)
    ).fetchall()


def recent_liminal_notes(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        "select * from notes where kind = 'liminal' order by created_at desc limit ?", (limit,)
    ).fetchall()


def cmd_start(args: argparse.Namespace) -> None:
    conn = connect()
    if active_session(conn):
        panel("Already Working", "A focus session is already running. Use `python focus.py status` to see it.", C.yellow)
        return
    conn.execute("insert into sessions (started_at) values (?)", (now_iso(),))
    conn.commit()
    panel("Session Started", "Keep working. When a distraction appears, trap it with:\npython focus.py note \"check shipping status\"", C.green)


def cmd_note(args: argparse.Namespace) -> None:
    conn = connect()
    session = active_session(conn)
    if not session:
        panel("No Active Session", "Start one first:\npython focus.py start", C.yellow)
        return
    body = " ".join(args.body).strip()
    if not body:
        body = input("Distraction note: ").strip()
    conn.execute(
        "insert into notes (session_id, kind, body, created_at) values (?, 'distraction', ?, ?)",
        (session.id, body, now_iso()),
    )
    conn.commit()
    panel("Noted", f"Captured without judgment:\n{body}", C.blue)


def cmd_liminal(args: argparse.Namespace) -> None:
    conn = connect()
    body = " ".join(args.body).strip()
    if not body:
        body = input("Liminal note: ").strip()
    conn.execute(
        "insert into notes (session_id, kind, body, created_at) values (null, 'liminal', ?, ?)",
        (body, now_iso()),
    )
    conn.commit()
    panel("Liminal Note Saved", body, C.magenta)


def cmd_end(args: argparse.Namespace) -> None:
    conn = connect()
    session = active_session(conn)
    if not session:
        panel("No Active Session", "There is no active focus session to end.", C.yellow)
        return
    rating = args.rating
    if rating is None:
        raw = input("Focus rating 1-5: ").strip()
        rating = int(raw or "3")
    summary = args.summary or input("Session summary, optional: ").strip()
    conn.execute(
        "update sessions set ended_at = ?, focus_rating = ?, summary = ? where id = ?",
        (now_iso(), rating, summary, session.id),
    )
    conn.commit()
    notes = notes_for_session(conn, session.id)
    duration = datetime.now() - parse_iso(session.started_at)
    body = f"Duration: {pretty_duration(duration.total_seconds())}\nFocus: {rating}/5\nDistractions captured: {len(notes)}"
    panel("Session Ended", body, C.green)


def pretty_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def parse_clock(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def in_focus_window(now: datetime, config: dict) -> bool:
    start = parse_clock(config["best_focus_start"])
    end = parse_clock(config["best_focus_end"])
    current = now.time()
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


def readiness_score(conn: sqlite3.Connection, config: dict) -> tuple[int, list[str]]:
    reasons: list[str] = []
    score = 55
    current = datetime.now()

    if in_focus_window(current, config):
        score += 18
        reasons.append("inside your configured best focus window")
    else:
        score -= 8
        reasons.append("outside your configured best focus window")

    sessions = latest_sessions(conn, 3)
    if sessions:
        ratings = [row["focus_rating"] for row in sessions if row["focus_rating"] is not None]
        if ratings:
            avg = sum(ratings) / len(ratings)
            score += int((avg - 3) * 8)
            reasons.append(f"recent focus average is {avg:.1f}/5")

        last = sessions[0]
        if last["ended_at"]:
            ended = parse_iso(last["ended_at"])
            minutes_since = (current - ended).total_seconds() / 60
            if minutes_since < 8:
                score -= 12
                reasons.append("very little recovery time since the last session")

            started = parse_iso(last["started_at"])
            session_minutes = (ended - started).total_seconds() / 60
            if session_minutes > int(config["long_session_minutes"]):
                score -= 12
                reasons.append("last session was long enough to create fatigue")

            distraction_count = len(notes_for_session(conn, last["id"]))
            if distraction_count >= 5:
                score -= 14
                reasons.append(f"last session had {distraction_count} distraction notes")
            elif distraction_count >= 2:
                score -= 6
                reasons.append(f"last session had {distraction_count} distraction notes")

    hour = current.hour
    if hour >= 22 or hour <= 5:
        score -= 18
        reasons.append("late-night or early-morning work has a higher fatigue risk")

    return max(0, min(100, score)), reasons


def build_context(conn: sqlite3.Connection, score: int, reasons: list[str]) -> dict:
    sessions = latest_sessions(conn, 3)
    packed_sessions = []
    for row in sessions:
        notes = notes_for_session(conn, row["id"])
        packed_sessions.append(
            {
                "started_at": row["started_at"],
                "ended_at": row["ended_at"],
                "focus_rating": row["focus_rating"],
                "summary": row["summary"],
                "distractions": [note["body"] for note in notes if note["kind"] == "distraction"],
            }
        )

    liminal = [row["body"] for row in recent_liminal_notes(conn, 5)]
    return {
        "current_time": datetime.now().strftime("%A %H:%M"),
        "readiness_score": score,
        "algorithm_reasons": reasons,
        "recent_sessions": packed_sessions,
        "recent_liminal_notes": liminal,
    }


def call_gemma(config: dict, context: dict, base: dict) -> dict | None:
    latest_distractions: list[str] = []
    if context["recent_sessions"]:
        latest_distractions = context["recent_sessions"][0].get("distractions", [])[-3:]
    liminal = context["recent_liminal_notes"][:3]
    compact_context = {
        "time": context["current_time"],
        "score": context["readiness_score"],
        "algorithm_recommendation": base["recommendation"],
        "algorithm_reason": base["reason"],
        "distractions": latest_distractions,
        "liminal_notes": liminal,
    }
    prompt = f"""
You are Driftlog, a local focus coach.
The algorithm has already chosen the recommendation. Use the private notes only to write a better short reason and next action.
Return only compact JSON with keys: confidence, reason, next_action.
Be practical, non-medical, non-moralizing, and under 22 words per field.
Context JSON:
{json.dumps(compact_context)}
""".strip()

    data = json.dumps(
        {
            "model": config["model"],
            "prompt": prompt,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.2, "num_predict": int(config["gemma_num_predict"])},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        config["ollama_url"],
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=int(config["gemma_timeout_seconds"])) as response:
            raw = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, socket.timeout, json.JSONDecodeError) as exc:
        return {"error": str(exc)}

    text = raw.get("response", "").strip()
    try:
        return json.loads(extract_json(text))
    except json.JSONDecodeError:
        return {
            "recommendation": "Continue with a smaller task",
            "confidence": 0.4,
            "reason": text[:300] or "Gemma responded, but not as JSON.",
            "next_action": "Pick a 10-minute task and reassess after it.",
        }


def extract_json(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return text
    return text[start : end + 1]


def fallback_recommendation(score: int) -> dict:
    if score >= 72:
        return {
            "recommendation": "Continue deep work",
            "confidence": 0.65,
            "reason": "Your local readiness score is high.",
            "next_action": "Start a focused block with one clear outcome.",
        }
    if score >= 50:
        return {
            "recommendation": "Continue with a smaller task",
            "confidence": 0.6,
            "reason": "You look workable, but not fully settled.",
            "next_action": "Choose a smaller next step that can finish in 20 minutes.",
        }
    return {
        "recommendation": "Take a 5-10 minute break",
        "confidence": 0.65,
        "reason": "Your local readiness score suggests recovery would help.",
        "next_action": "Step away briefly, then return and start with one tiny action.",
    }


def confidence_value(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.5


def cmd_next(args: argparse.Namespace) -> None:
    conn = connect()
    config = load_config()
    score, reasons = readiness_score(conn, config)
    context = build_context(conn, score, reasons)
    base = fallback_recommendation(score)
    if args.no_model:
        result = None
    else:
        print(f"{C.dim}Asking local Gemma ({config['model']}); this can take a minute on CPU...{C.reset}")
        result = call_gemma(config, context, base)
        if result and not result.get("error"):
            result = {**base, **result, "recommendation": base["recommendation"]}
    used_fallback = False
    fallback_reason = ""
    if result is None or result.get("error"):
        result = base
        used_fallback = True
        fallback_reason = "Used local algorithm only." if args.no_model else f"Gemma did not return before timeout; used local algorithm fallback. Last error: {result.get('error', 'timeout')}"

    color = C.green if "Continue" in result["recommendation"] else C.yellow
    body = "\n".join(
        [
            f"Readiness score: {score}/100",
            f"Recommendation: {C.bold}{result['recommendation']}{C.reset}",
            f"Confidence: {confidence_value(result.get('confidence', 0)):.2f}",
            f"Reason: {result.get('reason', 'No reason returned.')}",
            f"Next action: {result.get('next_action', 'Pick one small next step.')}",
        ]
    )
    if used_fallback:
        body += f"\n\n{C.dim}{fallback_reason}{C.reset}"
    panel("Next Move", body, color)


def cmd_status(args: argparse.Namespace) -> None:
    conn = connect()
    session = active_session(conn)
    if not session:
        panel("Idle", "No active focus session. Start with:\npython focus.py start", C.gray)
        return
    notes = notes_for_session(conn, session.id)
    started = parse_iso(session.started_at)
    body = f"Started: {started.strftime('%H:%M')}\nElapsed: {pretty_duration((datetime.now() - started).total_seconds())}\nDistractions: {len(notes)}"
    if notes:
        body += "\n\nRecent notes:\n" + "\n".join(f"- {note['body']}" for note in notes[-5:])
    panel("Working", body, C.cyan)


def cmd_config(args: argparse.Namespace) -> None:
    config = load_config()
    changed = False
    for key in ["model", "best_focus_start", "best_focus_end", "ollama_url", "gemma_timeout_seconds", "gemma_num_predict"]:
        value = getattr(args, key)
        if value is not None:
            config[key] = int(value) if key in {"gemma_timeout_seconds", "gemma_num_predict"} else value
            changed = True
    if changed:
        save_config(config)
    body = "\n".join(f"{key}: {value}" for key, value in config.items())
    panel("Config" if not changed else "Config Updated", body, C.magenta)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="focus",
        description="Driftlog: local distraction notes and Gemma-powered focus readiness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="Start a focus session.")
    start.set_defaults(func=cmd_start)

    note = sub.add_parser("note", help="Capture a distraction during active work.")
    note.add_argument("body", nargs="*")
    note.set_defaults(func=cmd_note)

    end = sub.add_parser("end", help="End the current focus session.")
    end.add_argument("--rating", "-r", type=int, choices=range(1, 6))
    end.add_argument("--summary", "-s", default="")
    end.set_defaults(func=cmd_end)

    liminal = sub.add_parser("liminal", help="Save a between-session liminal note.")
    liminal.add_argument("body", nargs="*")
    liminal.set_defaults(func=cmd_liminal)

    next_cmd = sub.add_parser("next", help="Ask whether to continue or take a break.")
    next_cmd.add_argument("--no-model", action="store_true", help="Use the local algorithm only.")
    next_cmd.set_defaults(func=cmd_next)

    status = sub.add_parser("status", help="Show current focus session.")
    status.set_defaults(func=cmd_status)

    config = sub.add_parser("config", help="View or update local config.")
    config.add_argument("--model")
    config.add_argument("--best-focus-start")
    config.add_argument("--best-focus-end")
    config.add_argument("--ollama-url")
    config.add_argument("--gemma-timeout-seconds", type=int)
    config.add_argument("--gemma-num-predict", type=int)
    config.set_defaults(func=cmd_config)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
