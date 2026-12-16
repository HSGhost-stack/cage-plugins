"""Private stdio bridge for Cage app releases with the base conversations schema.

Load the configured adapter in this child only. Account, history, transport,
approval and cancellation stay with the adapter. Translate validated Agent Link
options at the native request boundary, never in the installed app or its files.
"""
from contextvars import ContextVar
import importlib.util
from pathlib import Path
import sys

OPTIONS = ContextVar("send_options", default={})
SANDBOX = {"read-only": "readOnly", "workspace-write": "workspaceWrite",
           "danger-full-access": "dangerFullAccess"}


def adapt_codex(app):
    class LinkServer(app.AppServer):
        def request(self, method, params, *args, **kwargs):
            options = OPTIONS.get()
            if options and method in ("thread/start", "turn/start"):
                params = dict(params)
                if "model" in options:
                    params["model"] = options["model"]
                if "approval_policy" in options:
                    params["approvalPolicy"] = options["approval_policy"]
                if method == "turn/start" and "effort" in options:
                    params["effort"] = options["effort"]
                if "sandbox" in options:
                    mode = options["sandbox"]
                    if method == "thread/start":
                        params["sandbox"] = mode
                    else:
                        params["sandboxPolicy"] = {"type": SANDBOX[mode]}
            return super().request(method, params, *args, **kwargs)

    app.AppServer = LinkServer


def adapt_antigravity(app):
    rpc, agentapi = app.rpc, app.run_agentapi

    def request(hub, method, body, *args, **kwargs):
        model = OPTIONS.get().get("model")
        if model and method.endswith("/CreateConversation"):
            body = dict(body, model=model)
        elif model and method.endswith("/StartCascade"):
            # StartCascade has no model selector. Use the app's CLI fallback.
            raise app.Unreachable("model requires agentapi")
        return rpc(hub, method, body, *args, **kwargs)

    def command(home, args, *rest, **kwargs):
        model = OPTIONS.get().get("model")
        if model and args[:1] == ["new-conversation"]:
            args = [args[0], "--model=" + model, *args[1:]]
        return agentapi(home, args, *rest, **kwargs)

    app.rpc, app.run_agentapi = request, command


def configure(app, client):
    info = app.answer({"method": "initialize"})["serverInfo"]
    if info["name"] != client + "-app":
        return
    fields = next(t for t in app.TOOLS if t["name"] == "conversation_send")["inputSchema"]["properties"]
    if "model" in fields:
        return  # Native passthrough on already published intermediate releases.
    if client == "codex" and info["version"] in ("0.2.2", "0.2.4"):
        adapt_codex(app)
        keys = ("model", "effort", "approval_policy", "sandbox")
    elif client == "antigravity" and info["version"] in ("0.2.4", "0.2.6", "0.2.7"):
        adapt_antigravity(app)
        keys = ("model",)
    else:
        return
    fields.update({key: {"type": "string"} for key in keys})
    original = app.send

    def send(home, arguments):
        base = dict(arguments)
        options = {key: base.pop(key) for key in keys if key in base}
        if client == "antigravity" and options and base.get("id"):
            raise app.Refused("Antigravity 仅支持在新建对话时指定模型")
        token = OPTIONS.set(options)
        try:
            return original(home, base)
        finally:
            OPTIONS.reset(token)

    app.send = send


if __name__ == "__main__":
    client, script = sys.argv[1:]
    sys.argv = [script]
    sys.path[0] = str(Path(script).parent)
    spec = importlib.util.spec_from_file_location("cage_conversations", script)
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    configure(app, client)
    app.main()
