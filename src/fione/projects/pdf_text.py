"""The text layer of PDFs, in a process of its own: ``python -I <this file> <directory> <first>
<count> <max pages> <seconds a file> <max bytes of text a file> <max bytes of text of all>
<max bytes of memory>``.

Reads ``<directory>/<i>.pdf`` for ``i`` from ``first`` to ``count - 1`` and prints ``ready``, then
one line of JSON for each: ``{"status": "ok", "text": ...}``, or a status saying why it is not
read (``too_large`` for one over its limit, ``over`` when the text of all of them passes theirs,
which ends the run). A crafted PDF can loop or take much memory, which here ends one file, or this
process, and not the server. It
imports only the standard library and pypdf (which uses cryptography for AES), as it runs where
``fione`` cannot be imported.
"""

import json
import re
import signal
import sys
from pathlib import Path

# Left out of the text: they are no text, and each takes six bytes in the JSON of the answer.
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0e-\x1f]")


class _Slow(BaseException):
    """Not an Exception: the parser must not catch it and read on."""


def _alarm(_signum, _frame) -> None:
    raise _Slow


def _read(path: Path, max_pages: int, max_bytes: int) -> tuple[str, str]:
    from pypdf import PdfReader
    from pypdf.errors import DependencyError, FileNotDecryptedError, LimitReachedError

    try:
        # A PDF encrypted with an empty password (only its permissions restricted) opens.
        reader = PdfReader(path)
        if len(reader.pages) > max_pages:
            return "too_large", ""
        pages, size = [], 0
        for page in reader.pages:
            text = page.extract_text()
            size += len(text.encode("utf-8", "replace"))
            if size > max_bytes:
                return "too_large", ""
            pages.append(text)
    except (DependencyError, FileNotDecryptedError):
        return "encrypted", ""
    except (LimitReachedError, MemoryError):
        return "too_large", ""
    # surrogates in pairs become their character, and lone ones are replaced
    text = _CONTROLS.sub("", "\n".join(pages))
    return "ok", text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def main(
    folder: str,
    first: int,
    count: int,
    max_pages: int,
    secs: float,
    file_bytes: int,
    max_bytes: int,
) -> None:
    import pypdf  # noqa: F401  (before "ready", and never cut short by a file's time limit)

    signal.signal(signal.SIGALRM, _alarm)
    out = sys.stdout.buffer
    out.write(b"ready\n")
    out.flush()
    total = 0
    for index in range(first, count):
        try:
            signal.setitimer(signal.ITIMER_REAL, secs)
            status, text = _read(Path(folder) / f"{index}.pdf", max_pages, file_bytes)
            signal.setitimer(signal.ITIMER_REAL, 0)
        except _Slow:
            status, text = "timeout", ""
        except Exception:  # a damaged file raises many types
            signal.setitimer(signal.ITIMER_REAL, 0)
            status, text = "unreadable", ""
        total += len(text.encode())
        if total > max_bytes:
            status, text = "over", ""
        line = json.dumps({"status": status, "text": text}, ensure_ascii=False)
        out.write(line.encode() + b"\n")
        out.flush()
        if status == "over":
            return


if __name__ == "__main__":
    directory, first, count, max_pages, secs, file_bytes, max_bytes, memory = sys.argv[1:]
    try:
        import resource

        # the answer, which the server reads, is at most twice the text it holds
        output = 2 * int(max_bytes) + 2**24
        resource.setrlimit(resource.RLIMIT_FSIZE, (output, output))
        resource.setrlimit(resource.RLIMIT_AS, (int(memory), int(memory)))
    except (ImportError, ValueError, OSError):
        pass  # not enforced on this platform (memory, on macOS); the time limits still apply
    pages, seconds = int(max_pages), float(secs)
    main(directory, int(first), int(count), pages, seconds, int(file_bytes), int(max_bytes))
