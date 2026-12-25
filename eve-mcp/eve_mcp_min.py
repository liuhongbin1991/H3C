#!/usr/bin/env python3
"""EVE-NG MCP server（stdio 传输）。依赖：pip install mcp pyyaml

环境变量：EVE_URL / EVE_USER / EVE_PASS（默认 http://10.146.41.88 admin eve）
自检：python3 eve_mcp.py --selftest
"""

import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from mcp.server.fastmcp import FastMCP

URL = os.environ.get("EVE_URL", "http://10.146.41.88").rstrip("/")
USER = os.environ.get("EVE_USER", "admin")
PWD = os.environ.get("EVE_PASS", "eve")


class Eve:
    def __init__(self):
        self.token = None
        self.ctx = ssl._create_unverified_context()

    def _http(self, method, path, body=None):
        req = urllib.request.Request(
            URL + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        if self.token:
            req.add_header("Cookie", "unetlab_session=" + self.token)
        try:
            with urllib.request.urlopen(req, timeout=60, context=self.ctx) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                "HTTP %s %s %s: %s" % (exc.code, method, path,
                                       exc.read().decode("utf-8", "replace")[:300])
            )
        except urllib.error.URLError as exc:
            raise RuntimeError("连接 %s 失败：%s" % (URL, exc.reason))
        return json.loads(raw) if raw.strip() else {}

    def login(self):
        data = self._http("POST", "/api/auth/login",
                          {"username": USER, "password": PWD, "html5": "-1"})
        token = (data.get("data") or {}).get("token") if isinstance(data.get("data"), dict) else None
        if not token:
            raise RuntimeError("登录失败：%s" % json.dumps(data, ensure_ascii=False)[:300])
        self.token = token

    def call(self, method, path, body=None):
        if not self.token:
            self.login()
        try:
            return self._http(method, path, body)
        except RuntimeError as exc:
            if "HTTP 401" in str(exc) or "HTTP 403" in str(exc):
                self.token = None
                self.login()
                return self._http(method, path, body)
            raise

    def ok(self, method, path, body=None):
        data = self.call(method, path, body)
        if data.get("code") not in (None, 200):
            raise RuntimeError("%s %s 返回异常：%s" % (method, path, json.dumps(data, ensure_ascii=False)[:400]))
        return data


E = Eve()


def lab_path(lab, user=None):
    lab = str(lab).strip().lstrip("/")
    if lab.endswith(".unl"):
        return lab if "/" in lab else "%s/%s" % (user or USER, lab)
    return lab + ".unl" if "/" in lab else "%s/%s.unl" % (user or USER, lab)


def qp(path):
    return urllib.parse.quote(path, safe="/")


def if_index(iface):
    iface = str(iface).strip()
    if iface.isdigit():
        return int(iface)
    digits = re.findall(r"\d+", iface)
    if not digits:
        raise RuntimeError("无法从接口名 '%s' 推断序号，请写数字如 R1:1" % iface)
    return int(digits[-1])


def as_items(container):
    if isinstance(container, dict):
        out = []
        for key, val in container.items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault("id", key)
                out.append(item)
        return out
    return list(container or [])


def layout(path):
    data = E.ok("GET", "/api/labs/%s/topology" % qp(path)).get("data") or {}
    nodes = as_items(data.get("nodes"))
    return (
        {str(n["name"]): n for n in nodes if n.get("name")},
        {str(n.get("id")): n for n in nodes},
        as_items(data.get("networks")),
        as_items(data.get("links")),
    )


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


mcp = FastMCP("eve-ng")


@mcp.tool()
def eve_whoami() -> str:
    """验证 EVE-NG 连接与账号，返回地址、账号与 lab 数量。"""
    E.login()
    labs = E.ok("GET", "/api/labs/").get("data") or {}
    return dump({"url": URL, "user": USER, "token_ok": True,
                 "lab_count": len(labs) if isinstance(labs, (dict, list)) else 0})


@mcp.tool()
def eve_templates(keyword: str = "") -> str:
    """列出可用节点模板（按 keyword 过滤，如 vios、iol、linux）。"""
    data = E.ok("GET", "/api/list/templates/").get("data") or {}
    result = {}
    for node_type, templates in (data.items() if isinstance(data, dict) else []):
        names = sorted(templates.keys()) if isinstance(templates, dict) else [
            t.get("name") if isinstance(t, dict) else str(t) for t in (templates or [])]
        if keyword:
            names = [n for n in names if keyword.lower() in str(n).lower()]
        if names:
            result[node_type] = names
    return dump(result)


@mcp.tool()
def eve_labs() -> str:
    """列出所有 lab 及其节点数、描述。"""
    data = E.ok("GET", "/api/labs/").get("data") or {}
    if not isinstance(data, dict):
        return dump({"labs": data})
    return dump({path: {"name": (info or {}).get("name"),
                        "nodes": (info or {}).get("nodes"),
                        "description": (info or {}).get("description")}
                 for path, info in data.items()})


@mcp.tool()
def eve_lab_info(lab: str) -> str:
    """查看 lab 内节点、模板、状态与连线数量。"""
    path = lab_path(lab)
    by_name, _, networks, links = layout(path)
    return dump({
        "lab": path,
        "node_count": len(by_name),
        "nodes": {name: {"id": n.get("id"), "template": n.get("template"),
                         "type": n.get("type"), "status": n.get("status"),
                         "image": n.get("image")} for name, n in by_name.items()},
        "network_count": len(networks),
        "link_count": len(links),
    })


@mcp.tool()
def eve_lab_status(lab: str) -> str:
    """查看每个节点运行状态（1=运行，0=停止）。"""
    path = lab_path(lab)
    by_name, _, _, _ = layout(path)
    running = [n for n, v in by_name.items() if str(v.get("status")) in ("1", "True", "true")]
    stopped = [n for n in by_name if n not in running]
    return dump({"lab": path, "running": running, "stopped": stopped})


@mcp.tool()
def eve_lab_create(lab: str, description: str = "", on_exists: str = "error") -> str:
    """创建 lab。on_exists 可选 error（默认，已存在即报错）/reuse/recreate。"""
    path = lab_path(lab)
    exists = True
    try:
        E.ok("GET", "/api/labs/%s" % qp(path))
    except RuntimeError:
        exists = False
    if exists and on_exists == "error":
        return dump({"lab": path, "created": False, "reason": "已存在，未改动"})
    if exists and on_exists == "reuse":
        return dump({"lab": path, "created": False, "reason": "复用已有 lab"})
    if exists:
        E.call("DELETE", "/api/labs/%s" % qp(path))
    body = {"name": path.split("/")[-1], "path": "/" + path.rsplit("/", 1)[0],
            "description": description, "version": "1"}
    try:
        E.ok("POST", "/api/labs", body)
    except RuntimeError as exc:
        raise RuntimeError("%s\n创建参数=%s，可先用 eve_api 校准" % (exc, json.dumps(body)))
    return dump({"lab": path, "created": True})


@mcp.tool()
def eve_node_add(lab: str, name: str, template: str = "vios", node_type: str = "qemu",
                 image: str = "", ram: int = 512, ethernet: int = 2, config: str = "") -> str:
    """添加节点，返回 id。config 非空时写入 startup-config。"""
    path = lab_path(lab)
    body = {"name": name, "type": node_type, "template": template, "ram": ram,
            "ethernet": ethernet, "console": "telnet", "image": image}
    node_id = (E.ok("POST", "/api/labs/%s/nodes" % qp(path), body).get("data") or {}).get("id")
    if config and node_id is not None:
        E.call("POST", "/api/labs/%s/nodes/%s/config" % (qp(path), node_id), {"config": config})
    return dump({"lab": path, "node": name, "id": node_id})


@mcp.tool()
def eve_network_add(lab: str, name: str, network_type: str = "bridge") -> str:
    """添加共享网络（默认 bridge），返回 id。"""
    path = lab_path(lab)
    data = E.ok("POST", "/api/labs/%s/networks" % qp(path),
                {"name": name, "type": network_type}).get("data") or {}
    return dump({"lab": path, "network": name, "id": data.get("id")})


@mcp.tool()
def eve_link_add(lab: str, src: str, dst: str) -> str:
    """连接两端，格式 '节点名:接口'（Ethernet0/1 或序号），也可写网络名。"""
    path = lab_path(lab)
    by_name, by_id, networks, _ = layout(path)

    def endpoint(token):
        token = token.strip()
        if ":" in token:
            ref, iface = token.rsplit(":", 1)
            node = by_name.get(ref) or by_id.get(ref)
            if not node:
                raise RuntimeError("找不到节点 '%s'，现有：%s" % (ref, ", ".join(by_name)))
            return "%s:%s" % (node.get("id"), if_index(iface))
        for net in networks:
            if net.get("name") == token:
                return str(net.get("id"))
        node = by_name.get(token) or by_id.get(token)
        if node:
            return "%s:0" % node.get("id")
        raise RuntimeError("'%s' 既不是节点也不是网络" % token)

    body = {"src": endpoint(src), "dst": endpoint(dst)}
    data = E.ok("POST", "/api/labs/%s/links" % qp(path), body).get("data") or {}
    return dump({"lab": path, "src": body["src"], "dst": body["dst"], "id": data.get("id")})


@mcp.tool()
def eve_node_power(lab: str, action: str, node: str = "all") -> str:
    """电源操作：action=start/stop/wipe，node=节点名或 all。"""
    if action not in ("start", "stop", "wipe"):
        raise RuntimeError("action 只能是 start/stop/wipe")
    path = lab_path(lab)
    by_name, by_id, _, _ = layout(path)
    if node == "all":
        targets = list(by_name.values())
    else:
        found = by_name.get(node) or by_id.get(node)
        if not found:
            raise RuntimeError("找不到节点 '%s'" % node)
        targets = [found]
    results = {}
    for item in targets:
        try:
            E.call("GET", "/api/labs/%s/nodes/%s/%s" % (qp(path), item.get("id"), action))
            results[str(item.get("name") or item.get("id"))] = "ok"
        except RuntimeError as exc:
            results[str(item.get("name") or item.get("id"))] = str(exc)[:200]
    return dump({"lab": path, "action": action, "results": results})


@mcp.tool()
def eve_wait_running(lab: str, timeout: int = 300, interval: int = 10) -> str:
    """轮询直到全部节点启动或超时，返回仍未启动的节点。"""
    path = lab_path(lab)
    deadline = time.time() + timeout
    pending = []
    while time.time() < deadline:
        by_name, _, _, _ = layout(path)
        pending = [n for n, v in by_name.items() if str(v.get("status")) not in ("1", "True", "true")]
        if not pending:
            return dump({"lab": path, "all_running": True, "node_count": len(by_name)})
        time.sleep(interval)
    return dump({"lab": path, "all_running": False, "pending": pending})


@mcp.tool()
def eve_apply(spec: str, start: bool = True) -> str:
    """按 spec（JSON 或 YAML 字符串）幂等创建并启动 lab。

    示例：
      lab: ospf-triangle
      nodes:
        - {name: R1, template: vios}
        - {name: R2, template: vios}
      links:
        - [R1:Ethernet0/1, R2:Ethernet0/1]
    已存在的节点与连线会跳过，可重复执行。
    """
    try:
        data = json.loads(spec)
    except json.JSONDecodeError:
        try:
            import yaml
        except ImportError:
            raise RuntimeError("spec 非 JSON 且未装 pyyaml，请改传 JSON")
        data = yaml.safe_load(spec)
    lab = data.get("lab") or data.get("name")
    if not lab:
        raise RuntimeError("spec 缺少 lab 字段")
    path = lab_path(lab, data.get("user"))
    created = json.loads(eve_lab_create(path, data.get("description", ""), "reuse"))["created"]

    added = []
    for node in data.get("nodes") or []:
        by_name, _, _, _ = layout(path)
        if node["name"] in by_name:
            continue
        added.append(json.loads(eve_node_add(
            path, node["name"], node.get("template", "vios"), node.get("type", "qemu"),
            node.get("image", ""), int(node.get("ram", 512)),
            int(node.get("ethernet", 2)), node.get("config", ""))))
    linked = []
    for pair in data.get("links") or []:
        try:
            linked.append(json.loads(eve_link_add(path, pair[0], pair[1])))
        except RuntimeError as exc:
            linked.append({"pair": pair, "error": str(exc)[:200]})
    started = json.loads(eve_node_power(path, "start", "all")) if start else None
    return dump({"lab": path, "lab_created": created, "nodes_added": added,
                 "links": linked, "started": started})


@mcp.tool()
def eve_api(method: str, path: str, body: str = "") -> str:
    """直接调用 EVE-NG API（校准逃生口）。path 以 / 开头，body 为 JSON 字符串。"""
    return dump(E.call(method.upper(), path, json.loads(body) if body.strip() else None))


def selftest():
    print("EVE_URL =", URL)
    for label, fn in (("whoami", eve_whoami), ("labs", eve_labs), ("vios", lambda: eve_templates("vios"))):
        try:
            print("%-7s = %s" % (label, fn()[:1000]))
        except Exception as exc:
            print("%-7s 失败：%s" % (label, exc))
            sys.exit(1)


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else mcp.run()
