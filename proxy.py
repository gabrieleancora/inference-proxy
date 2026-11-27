import asyncio
import hashlib
import json
import logging
import os
import re
import ssl
import tomllib
from dataclasses import dataclass
from html import escape
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, web
from multidict import CIMultiDict
from yarl import URL

CONFIG = Path(os.getenv("CONFIG", "config/proxy.toml"))
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
INFERENCE = {
    "openai": {"v1/chat/completions", "v1/completions", "v1/embeddings", "v1/responses"},
    "ollama": {"api/chat", "api/generate", "api/embed", "v1/chat/completions",
               "v1/completions", "v1/embeddings"},
}
HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authenticate",
       "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}


@dataclass(frozen=True)
class Backend:
    name: str
    url: str
    kind: str
    discover: bool
    models: dict
    token: str


def config(raw):
    data = tomllib.loads(raw)
    nodes = []
    names, aliases = set(), set()
    if set(data) != {"backend"} or not isinstance(data["backend"], list) or not data["backend"]:
        raise ValueError("Serve almeno una sezione [[backend]]")
    for row in data["backend"]:
        if set(row) - {"name", "url", "kind", "discover", "models", "token_env"}:
            raise ValueError("Campo backend sconosciuto")
        name, url, kind = row["name"], URL(row["url"]), row["kind"]
        if not NAME.fullmatch(name) or name in names:
            raise ValueError("Nome backend non valido o duplicato")
        names.add(name)
        if url.scheme not in {"http", "https"} or not url.host or url.user is not None or url.query_string or url.fragment:
            raise ValueError("URL backend non valido")
        models, discover = row.get("models", {}), row.get("discover", True)
        if kind not in INFERENCE or type(discover) != bool or not isinstance(models, dict):
            raise ValueError("Controllare kind, discover e models")
        for alias, model in models.items():
            if not NAME.fullmatch(alias) or alias in aliases or not isinstance(model, str) or not model.strip():
                raise ValueError("Alias o ID modello non valido o duplicato")
            aliases.add(alias)
        token = os.environ[row["token_env"]] if "token_env" in row else ""
        nodes.append(Backend(name, str(url).rstrip("/"), kind, discover, models, token))
    return nodes


def auth(node):
    return {"Authorization": "Bearer " + node.token} if node.token else {}


def auto_alias(node, model):
    slug = re.sub("[^a-z0-9-]+", "-", model.lower()).strip("-")[:48] or "model"
    if slug != model:
        slug += "~" + hashlib.sha256(model.encode()).hexdigest()[:16]
    return node.name + "~" + slug


class Catalog:
    def __init__(self):
        self.routes = {}
        self.status = {}
        self.error = ""

    async def probe(self, node):
        if not node.discover:
            return [], "Configurazione manuale"
        path, key, field = ("v1/models", "data", "id") if node.kind == "openai" else ("api/tags", "models", "name")
        try:
            async with self.client.get(node.url + "/" + path, headers=auth(node),
                                       timeout=ClientTimeout(total=4), allow_redirects=False) as r:
                if r.status != 200:
                    return [], f"Catalogo HTTP {r.status}"
                rows = (await r.json(content_type=None))[key]
                if not isinstance(rows, list):
                    raise ValueError()
                ids = [item[field] for item in rows]
                if any(not isinstance(i, str) or not i.strip() for i in ids):
                    raise ValueError()
                return ids, "Catalogo aggiornato"
        except (ClientError, TimeoutError, ValueError, KeyError, TypeError):
            return [], "Catalogo non disponibile"

    async def refresh(self):
        try:
            nodes = config(CONFIG.read_text())
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            self.error = "Configurazione non valida. Ultimo catalogo valido mantenuto."
            logging.warning("Configurazione: %s", exc)
            return
        results = await asyncio.gather(*(self.probe(node) for node in nodes))
        routes, status = {}, {}
        for node, (ids, state) in zip(nodes, results):
            status[node.name] = state
            models = {auto_alias(node, i): i for i in ids if i not in node.models.values()}
            models.update(node.models)
            routes.update({alias: (node, model) for alias, model in models.items()})
        self.routes, self.status, self.error = routes, status, ""

    async def lifecycle(self, app):
        async with ClientSession(cookie_jar=DummyCookieJar(), auto_decompress=False,
                                 skip_auto_headers={"Accept-Encoding"},
                                 timeout=ClientTimeout(total=None, sock_connect=8)) as self.client:
            await self.refresh()

            async def poll():
                while True:
                    await asyncio.sleep(5)
                    await self.refresh()
            task = asyncio.create_task(poll())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def index(self, request):
        rows = []
        for alias, (node, model) in sorted(self.routes.items()):
            base = f"/{alias}"
            suffix = "/v1" if node.kind == "openai" else ""
            rows.append(f"<tr><td>{escape(model)}</td><td>{escape(node.name)}</td>"
                        f"<td><code>{base}{suffix}</code></td></tr>")
        state = " · ".join(f"{escape(n)} — {s}" for n, s in self.status.items())
        html = PAGE.replace("{{rows}}", "".join(rows) or '<tr><td colspan="3">Nessun modello disponibile</td></tr>')
        return web.Response(text=html.replace("{{state}}", state).replace("{{error}}", self.error),
                            content_type="text/html", headers={"Cache-Control": "no-store"})

    async def proxy(self, request):
        alias = request.match_info["alias"]
        if alias not in self.routes:
            raise web.HTTPNotFound(text="Modello sconosciuto")
        node, model = self.routes[alias]
        path = request.match_info.get("path", "")
        if path in {"", "v1/models"} and request.method == "GET":
            return web.json_response({"object": "list", "data": [{"id": model, "object": "model"}]})
        if path not in INFERENCE[node.kind]:
            raise web.HTTPNotFound(text="Endpoint sconosciuto")
        if request.method != "POST":
            raise web.HTTPMethodNotAllowed(request.method, ["POST"])
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError()
            body["model"] = model
            payload = json.dumps(body, allow_nan=False).encode()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Serve un oggetto JSON valido")
        headers = auth(node)
        if "Authorization" in request.headers:
            headers["Authorization"] = request.headers["Authorization"]
        headers["Content-Type"] = "application/json"
        headers["Accept"] = request.headers.get("Accept", "*/*")
        try:
            remote = await self.client.post(URL(node.url + "/" + path).with_query(request.query),
                                            headers=headers, data=payload, allow_redirects=False)
        except (TimeoutError, ClientError):
            raise web.HTTPBadGateway(text="Backend non raggiungibile")
        async with remote:
            blocked = HOP | {x.strip().lower() for x in remote.headers.get("Connection", "").split(",")}
            headers = CIMultiDict((k, v) for k, v in remote.headers.items() if k.lower() not in blocked)
            resp = web.StreamResponse(status=remote.status, headers=headers)
            await resp.prepare(request)
            async for chunk in remote.content.iter_any():
                await resp.write(chunk)
            return resp


PAGE = """<!doctype html><html lang="it"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="30">
<title>Modelli · DGX Spark</title><style>
*{box-sizing:border-box}body{font:16px/1.5 Inter,system-ui,sans-serif;color:#182821;background:#f1f5f0;
margin:0;padding:clamp(20px,6vw,80px)}main{max-width:1000px;margin:auto}h1{font-size:clamp(32px,6vw,56px);
letter-spacing:-.05em;margin-bottom:8px}section{overflow:auto;background:white;border:1px solid #c4d1c6;
border-radius:12px}table{width:100%;border-collapse:collapse;text-align:left}td,th{padding:14px 18px;
border-bottom:1px solid #dce4da}th{font-size:.85em;color:#324b3a}code{color:#175b42}small{color:#455b4c}
</style><main><h1>Modelli disponibili</h1><p>{{error}}</p><section><table><thead><tr><th>Modello</th>
<th>Server</th><th>Percorso API</th></tr></thead><tbody>{{rows}}</tbody></table></section>
<p><small>{{state}}</small></p></main></html>"""


if __name__ == "__main__":
    catalog = Catalog()
    app = web.Application(client_max_size=64 * 1024**2)
    app.cleanup_ctx.append(catalog.lifecycle)
    app.router.add_get("/", catalog.index)
    app.router.add_route("*", "/{alias}", catalog.proxy)
    app.router.add_route("*", "/{alias}/{path:.*}", catalog.proxy)
    tls = None
    if os.getenv("TLS_CERT") or os.getenv("TLS_KEY"):
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(os.environ["TLS_CERT"], os.environ["TLS_KEY"])
    web.run_app(app, host="0.0.0.0", port=int(os.getenv("PORT", "8443")), ssl_context=tls,
                handler_cancellation=True)
