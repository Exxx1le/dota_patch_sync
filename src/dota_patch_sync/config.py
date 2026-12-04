"""Read the local destination without adding a dotenv dependency."""

from pathlib import Path

from .valve import SyncError


def drive_directory(config=Path(".env")):
    if not config.is_file():
        raise SyncError("Create .env from .env.example and set DOTA_KB_DIR")
    values = []
    for line in config.read_text(encoding="utf-8-sig").splitlines():
        if line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator and key.strip() == "DOTA_KB_DIR":
            value = value.strip()
            if value.startswith(("'", '"')):
                quote = value[0]
                closing = value.find(quote, 1)
                if closing < 0 or (value[closing + 1:].strip()
                                   and not value[closing + 1:].lstrip().startswith("#")):
                    raise SyncError("Invalid quoted path for DOTA_KB_DIR in .env")
                value = value[1:closing]
            values.append(value)
    if len(values) != 1 or not values[0]:
        raise SyncError("Set exactly one nonempty DOTA_KB_DIR in .env")
    if "\0" in values[0]:
        raise SyncError("DOTA_KB_DIR contains an invalid path character")
    return Path(values[0])
