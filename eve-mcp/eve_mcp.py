#!/usr/bin/env python3
"""EVE-NG MCP server（stdio 传输）。

运行位置：Trae 桌面版所在的本机，也就是能直接访问 EVE-NG 的那台机器。
依赖：pip install mcp          （必需）
      pip install pyyaml       （可选，仅当 eve_apply 接收 YAML 字符串时需要）

环境变量：
  EVE_URL    EVE-NG 地址，默认 http://10.146.41.88
  EVE_USER   登录账号，默认 admin
  EVE_PASS   登录密码，默认 eve
  EVE_VERIFY "1" 时校验 HTTPS 证书，默认 0（自签证书场景）

自检（不经过 Trae，先确认能登录）：
  python eve_mcp.py --selftest

说明：不同 EVE-NG 版本（CE 5.x / 6.x）的 API 字段略有差异，所有调用都留了
eve_api 逃生口，校准阶段不必改代码。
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

CONFIG = {
    "url": os.environ.get("EVE_URL", "http://10.146.41.88").rstrip("/"),
    "user": os.environ.get("EVE_USER", "admin"),
    "password": os.environ.get("EVE_PASS", "eve"),
    "verify": os.environ.get("EVE_VERIFY", "0") == "1",
}


class EveError(RuntimeError):
    """EVE-NG 调用失败。"""


class EveClient:
    """最小可用的 EVE-NG REST 客户端：urllib 实现，无第三方依赖。"""

    def __init__(self):
        self.token = None
        self.ctx = ssl.create_default_context()
        if not CONFIG["verify"]:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    # ---------- 底层 HTTP ----------

    def _http(self, method, path, body=None, timeout=60):
        url = CONFIG["url"] + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        if self.token:
            req.add_header("Cookie", "unetlab_session=" + self.token)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self.ctx) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise EveError("HTTP %s %s %s -> %s" % (exc.code, method, path, detail[:400]))
        except urllib.error.URLError as exc:
            raise EveError("无法连接 %s：%s" % (url, exc.reason))
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"raw": raw}

    def login(self):
        resp = self._http(
            "POST",
            "/api/auth/login",
            {
                "username": CONFIG["user"],
                "password": CONFIG["password"],
                "html5": "-1",
            },
        )
        data = resp.get("data")
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise EveError("登录失败，返回：%s" % json.dumps(resp, ensure_ascii=False)[:400])
        self.token = token
        return token

    def call(self, method, path, body=None, timeout=60):
        """带自动重登的调用。"""
        if not self.token:
            self.login()
        try:
            return self._http(method, path, body, timeout)
        except EveError as exc:
            msg = str(exc)
            if "HTTP 401" in msg or "HTTP 403" in msg:
                self.token = None
                self.login()
                return self._http(method, path, body, timeout)
            raise

    def ok(self, method, path, body=None, timeout=60):
        """调用并校验 EVE-NG 业务返回码。"""
        resp = self.call(method, path, body, timeout)
        code = resp.get("code")
        if code not in (None, 200):
            raise EveError(
                "EVE 返回异常（%s %s）：%s"
                % (method, path, json.dumps(resp, ensure_ascii=False)[:400])
            )
        return resp


EVE = EveClient()

# ---------- 路径与解析辅助 ----------


def lab_path(lab, user=None):
    """把 'name' 或 'user/name.unl' 归一化成 API 需要的 'user/name.unl'。"""
    lab = str(lab).strip().lstrip("/")
    if lab.endswith(".unl"):
        return lab if "/" in lab else "%s/%s" % (user or CONFIG["user"], lab)
    if "/" in lab:
        return lab + ".unl"
    return "%s/%s.unl" % (user or CONFIG["user"], lab)


def q(path):
    """URL 编码，保留分隔符。"""
    return urllib.parse.quote(path, safe="/")


def if_index(iface):
    """把接口名折算成 EVE 的接口序号：Ethernet0/1 -> 1，Gi1/0/3 -> 3，2 -> 2。"""
    iface = str(iface).strip()
    if iface.isdigit():
        return int(iface)
    digits = re.findall(r"\d+", iface)
    if not digits:
        raise EveError("无法从接口名 '%s' 推断序号，请改用数字（如 R1:1）" % iface)
    return int(digits[-1])


def layout(path):
    """读取 lab 布局，返回 (nodes_by_name, nodes_by_id, networks, links)。

    兼容 dict/list 两种返回形态，避免版本差异导致解析失败。
    """
    resp = EVE.ok("GET", "/api/labs/%s/topology" % q(path))
    data = resp.get("data") or {}

    def as_items(container):
        if isinstance(container, dict):
            items = []
            for key, val in container.items():
                if isinstance(val, dict):
                    item = dict(val)
                    item.setdefault("id", key)
                    items.append(item)
            return items
        return list(container or [])

    nodes = as_items(data.get("nodes"))
    networks = as_items(data.get("networks"))
    links = as_items(data.get("links"))
    by_name = {}
    by_id = {}
    for node in nodes:
        nid = str(node.get("id"))
        by_id[nid] = node
        if node.get("name"):
            by_name[str(node["name"])] = node
    return by_name, by_id, networks, links


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


# ---------- MCP 工具 ----------

mcp = FastMCP("eve-ng")


@mcp.tool()
def eve_whoami() -> str:
    """验证连接与账号是否可用，返回当前 EVE-NG 地址、账号与 lab 数量。"""
    EVE.login()
    labs = EVE.ok("GET", "/api/labs/")
    data = labs.get("data") or {}
    return dump(
        {
            "url": CONFIG["url"],
            "user": CONFIG["user"],
            "token_ok": True,
            "lab_count": len(data) if isinstance(data, (dict, list)) else 0,
        }
    )


@mcp.tool()
def eve_templates(keyword: str = "") -> str:
    """列出可用节点模板（镜像）。keyword 用于按名称过滤，例如 vios、iol、linux。"""
    resp = EVE.ok("GET", "/api/list/templates/")
    data = resp.get("data") or {}
    result = {}
    for node_type, templates in (data.items() if isinstance(data, dict) else []):
        names = []
        if isinstance(templates, dict):
            names = sorted(templates.keys())
        elif isinstance(templates, list):
            names = [t.get("name") if isinstance(t, dict) else str(t) for t in templates]
        if keyword:
            names = [n for n in names if keyword.lower() in str(n).lower()]
        if names:
            result[node_type] = names
    return dump(result)


@mcp.tool()
def eve_labs() -> str:
    """列出所有 lab（路径 -> 名称/节点数/描述）。"""
    resp = EVE.ok("GET", "/api/labs/")
    data = resp.get("data") or {}
    if isinstance(data, dict):
        summary = {
            path: {
                "name": (info or {}).get("name"),
                "nodes": (info or {}).get("nodes"),
                "description": (info or {}).get("description"),
            }
            for path, info in data.items()
        }
    else:
        summary = {"labs": data}
    return dump(summary)


@mcp.tool()
def eve_lab_info(lab: str) -> str:
    """查看单个 lab 的节点、网络、连线概览。lab 可写 'name' 或 'user/name.unl'。"""
    path = lab_path(lab)
    by_name, _, networks, links = layout(path)
    return dump(
        {
            "lab": path,
            "node_count": len(by_name),
            "nodes": {
                name: {
                    "id": node.get("id"),
                    "template": node.get("template"),
                    "type": node.get("type"),
                    "status": node.get("status"),
                    "image": node.get("image"),
                }
                for name, node in by_name.items()
            },
            "network_count": len(networks),
            "link_count": len(links),
        }
    )


@mcp.tool()
def eve_lab_status(lab: str) -> str:
    """查看 lab 内每个节点的运行状态（1=运行，0=停止），用于启动后校验。"""
    path = lab_path(lab)
    by_name, _, _, _ = layout(path)
    running = []
    stopped = []
    for name, node in by_name.items():
        status = str(node.get("status"))
        (running if status in ("1", "True", "true") else stopped).append(name)
    return dump({"lab": path, "running": running, "stopped": stopped})


@mcp.tool()
def eve_lab_create(lab: str, description: str = "", on_exists: str = "error") -> str:
    """创建 lab。on_exists：error=已存在则报错（默认），reuse=直接复用，recreate=删除同名后重建。

    recreate 会丢失该 lab 内已有配置，仅在确认可清空时使用。
    """
    path = lab_path(lab)
    exists = True
    try:
        EVE.ok("GET", "/api/labs/%s" % q(path))
    except EveError:
        exists = False

    if exists and on_exists == "error":
        return dump({"lab": path, "created": False, "reason": "已存在，未做任何改动"})
    if exists and on_exists == "recreate":
        EVE.call("DELETE", "/api/labs/%s" % q(path))
    if exists and on_exists == "reuse":
        return dump({"lab": path, "created": False, "reason": "复用已有 lab"})

    name = path.split("/")[-1]
    body = {"name": name, "path": "/" + path.rsplit("/", 1)[0], "description": description,
            "version": "1"}
    try:
        EVE.ok("POST", "/api/labs", body)
    except EveError as exc:
        # 部分版本要求 path 为 "/" 或不允许带 .unl 后缀，给出可校准的提示
        raise EveError("%s\n创建 body=%s，如失败请用 eve_api 校准创建参数" % (exc, json.dumps(body)))
    return dump({"lab": path, "created": True})


@mcp.tool()
def eve_node_add(
    lab: str,
    name: str,
    template: str = "vios",
    node_type: str = "qemu",
    image: str = "",
    ram: int = 512,
    ethernet: int = 2,
    config: str = "",
) -> str:
    """向 lab 添加一个节点，返回其 id。config 为启动配置文本，非空时写入 startup-config。"""
    path = lab_path(lab)
    body = {
        "name": name,
        "type": node_type,
        "template": template,
        "ram": ram,
        "ethernet": ethernet,
        "console": "telnet",
        "image": image,
    }
    resp = EVE.ok("POST", "/api/labs/%s/nodes" % q(path), body)
    node_id = (resp.get("data") or {}).get("id")
    if config and node_id is not None:
        EVE.call(
            "POST",
            "/api/labs/%s/nodes/%s/config" % (q(path), node_id),
            {"config": config},
        )
    return dump({"lab": path, "node": name, "id": node_id})


@mcp.tool()
def eve_network_add(lab: str, name: str, network_type: str = "bridge") -> str:
    """添加一个网络（bridge/pvlans 等），返回网络 id，用于多节点共享一段二层。"""
    path = lab_path(lab)
    resp = EVE.ok(
        "POST", "/api/labs/%s/networks" % q(path), {"name": name, "type": network_type}
    )
    return dump({"lab": path, "network": name, "id": (resp.get("data") or {}).get("id")})


@mcp.tool()
def eve_link_add(lab: str, src: str, dst: str) -> str:
    """连接两个端点。格式 '节点名:接口'，接口可写 Ethernet0/1 或序号 1；也可写 '网络名'。"""
    path = lab_path(lab)
    by_name, by_id, networks, _ = layout(path)

    def endpoint(token):
        token = token.strip()
        if ":" in token:
            node_ref, iface = token.rsplit(":", 1)
            node = by_name.get(node_ref) or by_id.get(node_ref)
            if not node:
                raise EveError("找不到节点 '%s'，现有节点：%s" % (node_ref, ", ".join(by_name)))
            return "%s:%s" % (node.get("id"), if_index(iface))
        for net in networks:
            if net.get("name") == token:
                return str(net.get("id"))
        node = by_name.get(token) or by_id.get(token)
        if node:
            return "%s:0" % node.get("id")
        raise EveError("端点 '%s' 既不是节点也不是网络" % token)

    body = {"src": endpoint(src), "dst": endpoint(dst)}
    resp = EVE.ok("POST", "/api/labs/%s/links" % q(path), body)
    return dump({"lab": path, "src": body["src"], "dst": body["dst"],
                 "id": (resp.get("data") or {}).get("id")})


@mcp.tool()
def eve_node_power(lab: str, action: str, node: str = "all") -> str:
    """节点电源操作。action：start/stop/wipe；node 为节点名，'all' 表示全部节点。"""
    path = lab_path(lab)
    if action not in ("start", "stop", "wipe"):
        raise EveError("action 只能是 start/stop/wipe")
    by_name, by_id, _, _ = layout(path)
    targets = list(by_name.values()) if node == "all" else []
    if node != "all":
        found = by_name.get(node) or by_id.get(node)
        if not found:
            raise EveError("找不到节点 '%s'" % node)
        targets = [found]
    results = {}
    for item in targets:
        nid = item.get("id")
        try:
            EVE.call("GET", "/api/labs/%s/nodes/%s/%s" % (q(path), nid, action))
            results[str(item.get("name") or nid)] = "ok"
        except EveError as exc:
            results[str(item.get("name") or nid)] = str(exc)[:200]
    return dump({"lab": path, "action": action, "results": results})


@mcp.tool()
def eve_wait_running(lab: str, timeout: int = 300, interval: int = 10) -> str:
    """轮询直到所有节点进入运行状态或超时，返回仍未启动的节点列表。"""
    path = lab_path(lab)
    deadline = time.time() + timeout
    pending = []
    while time.time() < deadline:
        by_name, _, _, _ = layout(path)
        pending = [
            name
            for name, node in by_name.items()
            if str(node.get("status")) not in ("1", "True", "true")
        ]
        if not pending:
            return dump({"lab": path, "all_running": True, "node_count": len(by_name)})
        time.sleep(interval)
    return dump({"lab": path, "all_running": False, "pending": pending})


@mcp.tool()
def eve_apply(spec: str, start: bool = True) -> str:
    """按拓扑 spec 幂等创建并启动一个 lab。

    spec 为 JSON 或 YAML 字符串，示例：
      lab: ospf-triangle
      nodes:
        - {name: R1, template: vios, image: vios-15.7, ram: 512}
        - {name: R2, template: vios}
        - {name: R3, template: vios}
      links:
        - [R1:Ethernet0/1, R2:Ethernet0/1]
        - [R2:Ethernet0/2, R3:Ethernet0/1]
    已存在的节点/连线会被跳过，因此可以重复执行。
    """
    try:
        data = json.loads(spec)
    except json.JSONDecodeError:
        try:
            import yaml  # 可选依赖
        except ImportError:
            raise EveError("spec 不是合法 JSON，且未安装 pyyaml；请装 pyyaml 或改传 JSON")
        data = yaml.safe_load(spec)

    lab = data.get("lab") or data.get("name")
    if not lab:
        raise EveError("spec 缺少 lab 字段")
    path = lab_path(lab, data.get("user"))
    created = json.loads(eve_lab_create(path, data.get("description", ""), "reuse"))["created"]

    added = []
    for node in data.get("nodes") or []:
        name = node["name"]
        by_name, _, _, _ = layout(path)
        if name in by_name:
            continue
        result = json.loads(
            eve_node_add(
                path,
                name,
                node.get("template", "vios"),
                node.get("type", "qemu"),
                node.get("image", ""),
                int(node.get("ram", 512)),
                int(node.get("ethernet", 2)),
                node.get("config", ""),
            )
        )
        added.append(result)

    linked = []
    for pair in data.get("links") or []:
        try:
            linked.append(json.loads(eve_link_add(path, pair[0], pair[1])))
        except EveError as exc:
            linked.append({"error": str(exc)[:200], "pair": pair})

    started = None
    if start:
        started = json.loads(eve_node_power(path, "start", "all"))

    return dump(
        {
            "lab": path,
            "lab_created": created,
            "nodes_added": added,
            "links": linked,
            "started": started,
        }
    )


@mcp.tool()
def eve_api(method: str, path: str, body: str = "") -> str:
    """直接调用 EVE-NG API（校准逃生口）。path 以 / 开头，body 为 JSON 字符串。"""
    parsed = json.loads(body) if body.strip() else None
    resp = EVE.call(method.upper(), path, parsed)
    return dump(resp)


def selftest():
    print("EVE_URL =", CONFIG["url"])
    try:
        print("whoami  =", eve_whoami())
        print("labs    =", eve_labs()[:1200])
        print("vios    =", eve_templates("vios")[:1200])
    except EveError as exc:
        print("失败：", exc)
        sys.exit(1)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        mcp.run()
