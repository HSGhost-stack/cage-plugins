#!/usr/bin/env python3
"""Cage stdio boundary. Initialization and tool discovery never touch the vault."""
import json
import sys
import threading

sys.dont_write_bytecode = True

def field(kind="string", **kw):
    return dict(type=kind, **kw)

def tool(name, desc, props=None, required=(), public=False):
    schema = dict(type="object", properties=props or {}, additionalProperties=False)
    if required:
        schema["required"] = list(required)
    item = dict(name="vault_"+name, description=desc, inputSchema=schema)
    if not public:
        item["_meta"] = {"ui": {"visibility": ["app"]}}
    return item

version = {"version":field(description="备份编号，默认使用最新版本")}
page = {"offset":field("integer",minimum=0), "limit":field("integer",minimum=1,maximum=100)}
plan = {**version, "target":field(description="目标标识"), "source":field(description="优先来源，默认 auto")}
TOOLS = [
    tool("status","查看本机资料库、备份和还原点概况"),
    tool("backup","将个人技能、偏好、记忆与历史资料备份到本机资料库"),
    tool("diff","比较两份备份或查看本机资料的待备份变化",
         {**version, **page, "base":field(description="基准备份编号")}),
    tool("preview","查看指定目标的导入计划与冲突",{**plan, **page},["target"]),
    tool("apply","应用已预览的导入计划并创建还原点",{**plan,"plan_id":field()},["target","plan_id"]),
    tool("rollback","按还原点撤回导入",{"restore_id":field()},["restore_id"]),
    tool("export_zip","将一份备份导出为本机或共享目录中的压缩包",
         {**version,"destination":field(enum=["local","shared"])}),
    tool("import_zip","校验并读入指定目录内的备份压缩包",{"path":field()},["path"]),
    tool("auto","更改运行期间的自动备份开关",{"enabled":field("boolean")},["enabled"]),
    tool("search","按关键词查找资料库中的记忆或历史会话摘要",
         {**version, **page,"query":field(maxLength=200),"kind":field(enum=["all","memory","sessions"])},["query"],True),
    tool("read","分段读取资料库中的一条记忆或历史会话",
         {**version,"id":field(),"offset":page["offset"]},["id"],True),
]
BY_NAME = {x["name"]: x for x in TOOLS}

def handle_call(tool_name, arguments):
    try:
        schema = BY_NAME[tool_name]["inputSchema"]
        props = schema["properties"]
        if type(arguments) != dict or set(schema.get("required",[]))-arguments.keys():
            raise ValueError
        for k,v in arguments.items():
            spec = props[k]
            if type(v) != {"boolean":bool,"integer":int,"string":str}[spec["type"]]:
                raise ValueError
            if isinstance(v,str) and (len(v)>spec.get("maxLength",1024) or v not in spec.get("enum",[v])):
                raise ValueError
            if type(v) == int and not spec["minimum"]<=v<=spec.get("maximum",10**9):
                raise ValueError
    except (KeyError,ValueError,TypeError):
        return result({"error":"工具名称或参数无效"},True)
    try:
        import vault
        return result(vault.dispatch(tool_name[6:], arguments))
    except Exception as exc:
        msg = str(exc) if type(exc).__name__ == "VaultError" else "操作未完成，请检查资料格式、文件权限与可用空间。"
        return result({"error":msg},True)

def result(data, failed=False):
    return {"isError":failed,"content":[{"type":"text","text":json.dumps(data,ensure_ascii=False)}]}

def answer(msg):
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"protocolVersion":params.get("protocolVersion","2024-11-05"),
                "capabilities":{"tools":{}},"serverInfo":{"name":"agent-vault","version":"0.1.1"}}
    if method == "tools/list":
        return {"tools":TOOLS}
    if method == "ping":
        return {}
    if method == "tools/call":
        return handle_call(params.get("name"),params.get("arguments",{}))

def timer(stop):
    while not stop.wait(60):
        try:
            import vault
            vault.tick()
        except Exception:
            continue

if __name__ == "__main__":
    stop = threading.Event()
    threading.Thread(target=timer,args=(stop,),daemon=True).start()
    for raw in sys.stdin:
        reply = {"jsonrpc":"2.0","id":None}
        try:
            req = json.loads(raw)
            if "id" not in req:
                continue
            reply["id"] = req["id"]
            obj = answer(req)
            if obj is None:
                reply["error"] = {"code":-32601,"message":"method not found"}
            else:
                reply["result"] = obj
        except Exception:
            reply["error"] = {"code":-32600,"message":"invalid request"}
        print(json.dumps(reply),flush=True)
    stop.set()
