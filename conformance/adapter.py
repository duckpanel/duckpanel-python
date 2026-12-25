import json
import os
import sys
import threading

import duckpanel
from duckpanel import SDK_NAME, __version__
from duckpanel.endpoint import resolve_endpoint
from duckpanel.ttl import ttl_days

hello = {
    "sdk": SDK_NAME,
    "version": __version__,
    "contract": "1.3",
    "capabilities": [
        "release_on_events",
        "session_start",
        "screen_on_events",
        "groups",
        "device_info",
        "dev_environment",
        "storage",
        "sync_storage",
        "gzip",
        "exceptions",
        "instances",
        "await_flush",
    ],
    "skips": {
        "C-PLAT-5": "The standalone Python script lacks host package metadata.",
        "C-PLAT-8": "Headless Python has no shell background notifications.",
        "C-PLAT-9": "Python has no browser page lifecycle.",
        "C-PLAT-11": "Uncaught error hooks are covered by the SDK's own tests.",
        "C-PLAT-12": "The core has no console hook.",
    },
}
now = 0
output_lock = threading.Lock()


def send(message):
    with output_lock:
        print(json.dumps(message), flush=True)


def warn(text):
    send({"warning": text})


def execute(command):
    global now
    if command["cmd"] == "route_name":
        return duckpanel.route_name(command["route"])
    client = duckpanel.default_client(logger=warn)
    props = command.get("props")
    options = command.get("options", {})
    match command["cmd"]:
        case "endpoint":
            return resolve_endpoint(command.get("endpoint"), warn)
        case "init":
            if "flush_interval_ms" in options:
                options["flush_interval"] = options.pop("flush_interval_ms") / 1000
            duckpanel.init(
                command["key"],
                **options,
                storage_directory=os.environ["DUCKPANEL_CONFORMANCE_STATE_DIR"],
                logger=warn,
            )
            duckpanel.default_client()._clock = lambda: now / 1000
        case "clock":
            now += command["advance_ms"]
        case "time":
            client.time(command["name"])
        case "time_end":
            client.time_end(command["name"], props)
        case "group":
            client.group(command["type"], command.get("group_id"), command.get("props"))
        case "screen":
            client.screen(command["name"])
        case "route":
            client.screen(duckpanel.route_name(command["path"]))
        case "ttl_days":
            return ttl_days(command["ttl"], command["time_ms"])
        case "track":
            client.track(command["event"], props, **options)
        case "identify":
            client.identify(command["user_id"])
        case "set":
            client.set_user_properties(props)
        case "set_once":
            client.set_once(props)
        case "add":
            for key, value in props.items():
                client.increment(key, value)
        case "register":
            client.register(props)
        case "reset":
            client.reset()
        case "opt_out":
            client.opt_out()
        case "opt_in":
            client.opt_in()
        case "has_opted_out":
            return client.has_opted_out()
        case "capture_error":
            exc = Exception(command["message"])
            context = command.get("context")
            if command.get("unhandled"):
                client._capture(exc, context, handled=False, fatal=True)
            else:
                client.capture_error(exc, context)
        case "flush" | "background":
            client.flush()
        case "close":
            client.close()
        case _:
            raise ValueError("Unknown command")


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
