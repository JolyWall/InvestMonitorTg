import argparse
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile


def copy_database(source: Path, destination: Path) -> None:
    if destination.exists():
        raise FileExistsError("Файл назначения уже существует")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        with (
            closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(temp)) as dst,
        ):
            src.backup(dst, pages=128)
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Копия SQLite повреждена")
            if dst.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError("Копия содержит нарушения внешних ключей")
            dst.execute("PRAGMA journal_mode=DELETE")
        with temp.open("rb") as handle:
            os.fsync(handle.fileno())
        os.link(temp, destination)
        dir_fd = os.open(destination.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        temp.unlink(missing_ok=True)


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Согласованная проверенная копия базы SQLite")
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--timestamped", action="store_true", help="Назначение является каталогом")
    args = parser.parse_args()
    destination = args.destination
    if args.timestamped:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        destination /= f"invest-monitor-{stamp}.db"
    copy_database(args.source, destination)
    print("Копия создана и проверена.")


if __name__ == "__main__":
    main()
