#!/usr/bin/env python3
"""List, search and read chief's stored chats, by asking chief over the shell's line.

Standard library only. Prints text for reading, or the raw answer with ``--json``.
"""

import argparse
import fcntl
import json
import os
import socket
import sys
import uuid
from datetime import datetime
from typing import Any


def ask(question: dict[str, Any]) -> dict[str, Any]:
    """Ask chief one question.

    Args:
        question: The query's name and its arguments.

    Returns:
        The answer.

    Raises:
        SystemExit: There is no line, or it closed.
    """
    if "CHIEF_LINE" not in os.environ:
        sys.exit("no line to chief here: run this in a chat's own shell, offline")
    mark = uuid.uuid4().hex
    with open(os.environ["CHIEF_LINE_LOCK"], "a") as lock:  # made anew if cleaned up
        fcntl.flock(lock, fcntl.LOCK_EX)  # one question on the line at a time
        with socket.socket(fileno=os.dup(int(os.environ["CHIEF_LINE"]))) as line:
            try:
                line.sendall(json.dumps({**question, "id": mark}).encode() + b"\n")
                for raw in line.makefile("rb"):
                    answer: dict[str, Any] = json.loads(raw)
                    if answer.pop("id", None) == mark:  # else a killed program's answer
                        return answer
            except ConnectionError:  # closed before or while asking
                pass
    sys.exit("chief closed the line; it is back with this chat's next new shell")


def _when(stamp: str | None) -> str:
    if stamp is None:
        return "never"
    return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")


def _show(answer: dict[str, Any]) -> None:
    for chat in answer.get("chats", ()):
        last, count = _when(chat["last"]), chat["messages"]
        print(f"{chat['chat']}  ({chat['channel']}, {count} messages, last {last})")
    for said in answer.get("messages", ()):
        head = f"#{said['id']} {said['chat']} {_when(said['at'])} {said['who']}"
        # Indented, so that no line of a text can pass for the next message.
        print("\n    ".join(f"{head}: {said['text']}".splitlines()))
    if answer.get("messages") == []:
        print("no messages found")
    if "more_before" in answer:
        print(f"-- older ones: repeat with --before {answer['more_before']}")


def main() -> None:
    """Run one query from the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    queries = parser.add_subparsers(dest="query", required=True)
    chats = queries.add_parser("chats", help="list the chats you may read")
    search = queries.add_parser("search", help="find messages holding every word")
    search.add_argument("words", nargs="+")
    search.add_argument("--chat", help="only this chat")
    search.add_argument("--since", help="a date or time, like 2026-12-30")
    search.add_argument("--until", help="a date or time; it is not included itself")
    read = queries.add_parser("read", help="read a chat, its end by default")
    read.add_argument("chat", nargs="?", help="which chat; left out, your own")
    read.add_argument("--around", type=int, metavar="ID", help="around this message")
    for query in (search, read):
        query.add_argument("--before", type=int, metavar="ID", help="older than this")
        query.add_argument("--limit", type=int, help="how many messages")
    for query in (chats, search, read):
        query.add_argument("--json", action="store_true", help="print the raw answer")
    given = {key: value for key, value in vars(parser.parse_args()).items() if value}
    raw = given.pop("json", False)
    if "words" in given:
        given["words"] = " ".join(given["words"])
    answer = ask(given)
    if "error" in answer:
        sys.exit(f"error: {answer['error']}")
    print(json.dumps(answer, indent=1)) if raw else _show(answer)


if __name__ == "__main__":
    main()
