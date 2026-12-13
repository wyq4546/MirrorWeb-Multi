"""Local, rotating diagnostics. Store operation metadata, never media or typed content."""
import json
import logging
import os
from datetime import datetime
from logging.handlers import RotatingFileHandler

logger = logging.getLogger("mirrorweb.events")
logger.propagate = False
logger.addHandler(logging.NullHandler())


def configure(directory):
    directory.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(directory / "mirrorweb.log", maxBytes=16*1024*1024,
                                  backupCount=8, encoding="utf-8")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    record("startup")


def record(event, device="", **details):
    if not logger.isEnabledFor(logging.INFO):
        return
    entry = {"time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
             "pid": os.getpid(), "event": event, "device": str(device or "")[-5:]}
    entry.update(details)
    logger.info(json.dumps(entry, ensure_ascii=False, separators=(",", ":"), default=str))


def command_info(message):
    fields = {}
    for key in ("codec", "maxFps", "jpegQuality", "maxLongEdge", "audio", "wireless",
                "mode", "state", "clientTime", "seq"):
        value = message.get(key)
        if isinstance(value, (int, float, bool)) or isinstance(value, str) and len(value) < 40:
            fields[key] = value
    cmd = message.get("cmd")
    if cmd == "button":
        fields["button"] = str(message.get("name", ""))[:32]
    if cmd == "touch" and isinstance(message.get("points"), list):
        fields["points"] = [
            {key: round(value, 4) if isinstance(value, (float, int)) else str(value)[:8]
             for key, value in point.items() if key in ("action", "normalizedX", "normalizedY")}
            for point in message["points"][:5] if isinstance(point, dict)
        ]
    return fields


def browser(message):
    fields = {}
    for key in ("action", "codec", "reason", "target", "phase"):
        if isinstance(message.get(key), str):
            fields[key] = message[key][:64]
    for key in ("fps", "renderMs", "ageMs", "clientTime", "seq", "selected", "enabled", "visible"):
        if isinstance(message.get(key), (bool, int, float)):
            fields[key] = message[key]
    record("browser", message.get("device"), **fields)


def sample(state):
    session = state["session"]
    if not session:
        return
    status = session.get("status") or {}
    record("stream", session["udid"], ready=state["bridge"]["ready"],
           **{k: session.get(k) for k in ("framesSent", "bytesSent", "lastCopyAge",
                                         "lastChangeAge", "encoded", "presented", "ackTimeouts",
                                         "codec", "encodeMs", "rejectedCopies")},
           **{k: status.get(k) for k in ("state", "videoFrames", "audioPackets", "fps",
                                        "failureKind", "failureStage", "errorCode")})
