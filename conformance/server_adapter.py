import json
import sys
import threading

from duckpanel import SDK_NAME, __version__, server
from duckpanel.endpoint import resolve_endpoint
from duckpanel.ttl import ttl_days

hello = {
    "sdk": SDK_NAME,
    "version": __version__,
    "contract": "1.3",
    "capabilities": [
        "release_on_events",
        "server",
        "groups",
        "context",
        "signals",
        "gzip",
        "exceptions",
        "instances",
        "await_flush",
    ],
    "skips": {},
}
now = 0
handles = {}
timers = {}
output_lock = threading.Lock()


def send(message):
    with output_lock:
        print(json.dumps(message), flush=True)


def warn(text):
    send({"warning": text})


def execute(command):
    global now
    client = server.default_client(logger=warn)
    props = command.get("props")
    options = command.get("options", {})
    match command["cmd"]:
        case "endpoint":
            return resolve_endpoint(command.get("endpoint"), warn)
        case "init":
            if "flush_interval_ms" in options:
                options["flush_interval"] = options.pop("flush_interval_ms") / 1000
            server.init(
                command["key"],
                **options,
                logger=warn,
            )
            server.default_client()._clock = lambda: now / 1000
        case "clock":
            now += command["advance_ms"]
        case "time_end":
            timers[command["timer"]].end(props)
        case "ttl_days":
            return ttl_days(command["ttl"], command["time_ms"])
        case "context":
            handle = str(command["id"])
            handles[handle] = client.context(command.get("distinct_id"), props)
            return handle
        case "group":
            client.group(
                command["distinct_id"], command["type"], command.get("group_id"), props
            )
        case "flush":
            client.flush()
        case "shutdown" | "close":
            client.shutdown()
        case "track" | "set" | "set_once" | "add" | "capture_error" | "time":
            context = command.get("context")
            scoped = isinstance(context, str)
            target = handles[context] if scoped else client
            identity = {}
            if "distinct_id" in command:
                identity["distinct_id"] = command["distinct_id"]
            match command["cmd"]:
                case "time":
                    handle = str(command["id"])
                    timers[handle] = target.time(command["name"], **identity)
                    return handle
                case "track":
                    target.track(
                        event=command["event"], props=props, **identity, **options
                    )
                case "set":
                    target.set_user_properties(properties=props, **identity)
                case "set_once":
                    target.set_once(properties=props, **identity)
                case "add":
                    for key, value in props.items():
                        target.increment(name=key, by=value, **identity)
                case "capture_error":
                    error = Exception(command["message"])
                    if scoped:
                        target.capture_error(error, **identity)
                    else:
                        client.capture_error(error, context, **identity)
        case _:
            raise ValueError("unsupported command")


send({"hello": hello})
for line in sys.stdin:
    command = json.loads(line)
    try:
        value = execute(command)
    except Exception as error:  # noqa: BLE001 - report command failures to the runner
        send({"id": command["id"], "ok": False, "error": str(error)})
    else:
        send({"id": command["id"], "ok": True, "value": value})
    if command["cmd"] == "close":
        break
