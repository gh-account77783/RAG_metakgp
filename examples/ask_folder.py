"""Example app: put a folder of documents into GraphMind, then ask questions about them.

    python examples/ask_folder.py app.json ~/Documents/contracts

Prints each sentence with where it came from, and marks any the sources do not support.
"""
from pathlib import Path
import sys

from graphmind_client import GraphMind, GraphMindError

TYPES = {".pdf", ".docx", ".txt", ".md", ".csv"}
MARKS = {"supported": " ", "unsupported": "! NOT SUPPORTED:", "unchecked": "? NOT CHECKED:"}


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("Usage: python examples/ask_folder.py APP_FILE FOLDER")
    folder = Path(sys.argv[2])
    files = sorted(path for path in folder.iterdir() if path.suffix.lower() in TYPES)
    if not files:
        sys.exit(f"No documents found in {folder}")

    with GraphMind.from_file(sys.argv[1]) as rag:
        have = {document.name for document in rag.documents() if document.status == "ready"}
        for path in files:
            if path.name in have:
                print(f"Already there: {path.name}")
                continue
            print(f"Adding {path.name} ...", end=" ", flush=True)
            try:
                print(rag.upload(path).status)
            except GraphMindError as exc:
                print(f"skipped ({exc})")

        print("\nAsk a question, or press Enter to stop.")
        while question := input("\n> ").strip():
            try:
                answer = rag.ask(question)
            except GraphMindError as exc:
                print(f"Sorry, that failed: {exc}")
                continue
            if not answer.found:
                print("Your documents do not answer that.")
            for sentence in answer.sentences:
                where = "; ".join(f"{source.document}, {source.locator}" for source in sentence.sources)
                print(f"{MARKS[sentence.support]} {sentence.text}  [{where}]")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print()
    except GraphMindError as exc:
        sys.exit(f"{exc}. Is the server running?" if not exc.status else str(exc))
