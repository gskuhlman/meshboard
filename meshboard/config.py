import tomllib
from pathlib import Path

DEFAULTS = {
    "server": {"name": "Meshboard", "database": "meshboard.db", "join": "open", "admins": [],
               "require_encrypted": True, "boards": ["General"]},
    "radio": {"serial_port": "", "tcp_host": ""},
    "limits": {"message_bytes": 200, "send_gap_seconds": 4.0, "ack_timeout_seconds": 60, "retries": 1,
               "commands_per_minute": 12, "searches_per_hour": 10},
    "search": {"enabled": True, "engines": "duckduckgo,yahoo,brave", "region": "us-en",
               "results": 6, "read_pages": 3, "slow_notice_seconds": 12},
    "weather": {"enabled": True, "units": "us", "alert_check_minutes": 5},
    "location": {"wait_seconds": 45},
    "knowledge": {"folder": "knowledge"},
    "ai": {"enabled": True, "questions_per_hour": 20},
    "web": {"enabled": False, "port": 9080, "url": "", "sign_in_code": True},
    "backup": {"enabled": True, "folder": "backups", "hour": 3, "keep": 14},
    "health": {"low_battery": 30, "quiet_hours": 12},
    "ollama": {"enabled": True, "url": "http://127.0.0.1:11434", "model": "gemma4:latest",
               "timeout_seconds": 120},
}


def load(path=None):
    """Defaults overlaid with the file. Unknown names are errors, so typos don't pass silently."""
    cfg = {section: dict(values) for section, values in DEFAULTS.items()}
    if path and Path(path).exists():
        for section, values in tomllib.loads(Path(path).read_text(encoding="utf-8")).items():
            if section not in cfg:
                raise ValueError(f"{path}: unknown section [{section}]")
            for key, value in values.items():
                if key not in cfg[section]:
                    raise ValueError(f"{path}: unknown setting {section}.{key}")
                cfg[section][key] = value
    if cfg["server"]["join"] not in ("open", "approval"):
        raise ValueError('server.join must be "open" or "approval"')
    if cfg["weather"]["units"] not in ("us", "metric"):
        raise ValueError('weather.units must be "us" or "metric"')
    if cfg["backup"]["hour"] not in range(24):
        raise ValueError("backup.hour must be 0 to 23")
    cfg["config_file"] = str(path) if path and Path(path).exists() else ""      # so backups can include it
    cfg["server"]["admins"] = [a.lower() for a in cfg["server"]["admins"]]
    return cfg
