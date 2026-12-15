"""Run with python3 roles/proxy/tests/test_backend_unavailable.py (Docker, Jinja2, PyYAML)."""

from contextlib import contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


ROLE = Path(__file__).resolve().parents[1]
READ = {"jsonrpc": "2.0", "method": "eth_blockNumber", "id": 0}
WRITE = dict(READ, method="eth_sendRawTransaction", id="write")


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def ansible_stub():
    """The file the role installs before node-discovery's first update."""
    tasks = yaml.safe_load((ROLE / "tasks/main.yaml").read_text())
    return next(t for t in tasks if t["name"] == "Create stub backends.generated.lua")["copy"]["content"]


@contextmanager
def proxy(*, discovery=True, synced=True, **backends):
    """Serve the role's actual locations with two stub nodes in a disposable OpenResty."""
    env = Environment(undefined=StrictUndefined, trim_blocks=True)
    env.filters["bool"] = bool
    values = yaml.safe_load((ROLE / "defaults/main.yaml").read_text())
    values.update(proxy_public_domains=["public.test"], proxy_unlimited_domains=["secure.test"],
                  proxy_api_keys=["key"], proxy_vts_enabled=False,
                  proxy_node_discovery_enabled=discovery)
    if not discovery:
        values.update(proxy_rollup_leader_ip="127.0.0.1", proxy_rollup_follower_ip="127.0.0.2",
                      rollup_http_port=9001)

    def render(template):
        return env.from_string((ROLE / "templates" / template).read_text()).render(**values)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        conf = root / "conf.d"
        conf.mkdir()
        for template in (ROLE / "templates/conf.d").glob("*.j2"):
            (conf / template.stem).write_text(render("conf.d/" + template.name))
        with (conf / "http-base.conf").open("a") as out:
            out.write("""
server { listen 127.0.0.1:9001; return 200 "leader"; }
server { listen 127.0.0.1:9002;
    listen 127.0.0.2:9001;
    location / { return 200 "follower"; }
    location /failure { return 503 "node error"; }
}
""")
        def write_backends(nodes):
            # Same shape as node-discovery's create_lua_backend_cache_content.
            (root / "backends.generated.lua").write_text(
                "local want = {\n" +
                "".join(f'  {name} = "127.0.0.1:{port}",\n' for name, port in nodes.items()) +
                "}\nlocal c = ngx.shared.backend_cache\n"
                "for k, v in pairs(want) do c:set(k, v) end\n"
                "for _, k in ipairs(c:get_keys(0)) do\n  if want[k] == nil then c:delete(k) end\nend")

        if synced:
            write_backends(backends)
        else:
            (root / "backends.generated.lua").write_text(ansible_stub())
        (root / "nginx.conf").write_text(render("openresty.conf.j2").replace(
            "worker_processes auto", "worker_processes 1").replace(
            "/var/log/nginx/error.log", "stderr").replace("/var/log/nginx/access.log", "/tmp/access.log"))
        (root / "mime.types").write_text("types {}")
        # The nginx worker loads the Lua module as nobody, whatever the umask here.
        for path in (root, *root.rglob("*")):
            path.chmod(0o755 if path.is_dir() else 0o644)
        container = docker("run", "--detach", "--publish", "127.0.0.1::80", "--ulimit", "nofile=4096",
                           "--volume", f"{root}:/usr/local/openresty/nginx/conf:ro",
                           "openresty/openresty:1.31.1.1-alpine")
        try:
            port = int(docker("port", container, "80/tcp").split(":")[-1])
            client = HTTPConnection("127.0.0.1", port, timeout=5)

            def reload_backends(**nodes):
                client.close()
                write_backends(nodes)
                docker("exec", container, "openresty", "-s", "reload")

            def request(path, body=None, *, secure=False, method=None, **headers):
                headers["Host"] = "secure.test" if secure else "public.test"
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    if not isinstance(body, str):
                        body = json.dumps(body)
                client.request(method or ("GET" if body is None else "POST"), path, body, headers)
                response = client.getresponse()
                return response.status, response.headers, response.read().decode()

            for _ in range(50):
                try:
                    request("/health")
                    break
                except ConnectionError:
                    client.close()
                time.sleep(0.1)
            else:
                raise RuntimeError("OpenResty did not start")
            try:
                yield request, reload_backends
            finally:
                client.close()
        except Exception:
            print(docker("logs", container))
            raise
        finally:
            docker("rm", "--force", container)


class ProxyTest(unittest.TestCase):
    def assert_unavailable(self, response, expected_body):
        status, headers, body = response
        self.assertEqual(status, 503)
        self.assertEqual(headers["X-Sov-Error-Code"], "backend_unavailable")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertEqual(headers["Access-Control-Expose-Headers"], "X-Sov-Error-Code")
        self.assertTrue(headers["X-Request-ID"])
        self.assertEqual(json.loads(body), expected_body)

    def assert_rpc_unavailable(self, response):
        """Every JSON-RPC POST gets the same response, whatever its body."""
        self.assert_unavailable(response, {
            "jsonrpc": "2.0", "id": None,
            "error": {"code": -32002, "message": "Backend unavailable",
                      "data": {"code": "backend_unavailable"}},
        })

    def assert_http_unavailable(self, response):
        self.assert_unavailable(response, {
            "status": 503, "message": "Backend unavailable", "details": {"code": "backend_unavailable"},
        })

    def test_empty_discovery(self):
        with proxy() as (request, _):
            self.assertEqual(request("/health")[0], 200)
            self.assertEqual(request("/rpc/wrong", READ, secure=True)[0], 401)
            status, headers, _ = request("/rpc", method="OPTIONS", Origin="https://app.test",
                                         **{"Access-Control-Request-Method": "POST"})
            self.assertEqual(status, 204)
            self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
            self.assert_http_unavailable(request("/ledger/slots/latest"))
            self.assert_http_unavailable(request("/rpc/key/ledger/slots/latest", secure=True))
            self.assert_http_unavailable(request("/rpc", Upgrade="websocket"))
            self.assert_rpc_unavailable(request("/", READ))
            self.assert_rpc_unavailable(request("/rpc/", dict(READ, id=2**64 - 1)))
            self.assert_rpc_unavailable(request("/rpc/key", WRITE, secure=True))
            buffered = dict(READ, params=["x" * 150000])  # Spooled to a temp file.
            self.assert_rpc_unavailable(request("/rpc/key/rpc/", buffered, secure=True))

            # The body is never parsed: batches, notifications and garbage all
            # get the one response, and its size does not depend on the request.
            notification = {"jsonrpc": "2.0", "method": "eth_blockNumber"}
            for payload in ([READ, notification, WRITE], notification, [0] * 100000,
                            dict(READ, params=None), "{", [], {}):
                self.assert_rpc_unavailable(request("/rpc", payload))

    def test_follower_only(self):
        with proxy(follower_1=9002) as (request, _):
            self.assertEqual(request("/rpc", READ)[2], "follower")
            self.assertEqual(request("/rpc", [READ, dict(READ, id=1)])[2], "follower")
            for method in ("eth_sendRawTransaction", "eth_sendRawTransactionSync", "realtime_sendRawTransaction"):
                self.assert_rpc_unavailable(request("/rpc", dict(WRITE, method=method)))
            self.assertEqual(request("/rpc", [READ, WRITE])[2], "follower")
            self.assert_http_unavailable(request("/sequencer/ready"))
            self.assert_http_unavailable(request("/sequencer/txs/", {}))
            self.assert_http_unavailable(request("/rpc/key", secure=True, Upgrade="websocket"))
            status, headers, body = request("/failure")
            self.assertEqual((status, body), (503, "node error"))
            self.assertNotIn("X-Sov-Error-Code", headers)

    def test_outage_and_recovery_on_reload(self):
        with proxy(leader=9001) as (request, reload_backends):
            self.assertEqual(request("/", READ)[2], "leader")
            self.assertEqual(request("/rpc/key", WRITE, secure=True)[2], "leader")
            for nodes, expected_status in [({}, 503), ({"leader": 9001}, 200)]:
                reload_backends(**nodes)
                for _ in range(50):
                    if request("/sequencer/ready")[0] == expected_status:
                        break
                    time.sleep(0.1)
                else:
                    self.fail(f"Discovery update did not take effect for {nodes}")
                if nodes:
                    self.assertEqual(request("/", READ)[2], "leader")
                else:
                    self.assert_rpc_unavailable(request("/", READ))

    def test_health_waits_for_first_discovery_update(self):
        with proxy(synced=False) as (request, reload_backends):
            status, _, body = request("/health")
            self.assertEqual((status, body), (503, "waiting for node discovery\n"))
            self.assertEqual(request("/health", secure=True)[0], 503)
            self.assert_rpc_unavailable(request("/", READ))
            # An empty cluster is still a successful read.
            reload_backends()
            for _ in range(50):
                if request("/health")[0] == 200:
                    break
                time.sleep(0.1)
            else:
                self.fail("The first discovery update did not clear the marker")
            self.assertEqual(request("/health", secure=True)[:3:2], (200, "healthy\n"))
            self.assert_rpc_unavailable(request("/", READ))

    def test_discovery_update_prunes_stale_nodes(self):
        with proxy(leader=9001, follower_1=9002) as (request, reload_backends):
            self.assertEqual(request("/rpc", READ)[2], "follower")
            reload_backends(leader=9001)
            for _ in range(50):
                if request("/rpc", READ)[2] == "leader":
                    break
                time.sleep(0.1)
            else:
                self.fail("The withdrawn follower kept receiving reads")
            self.assertEqual(request("/rpc", WRITE)[2], "leader")

    def test_static_backends(self):
        with proxy(discovery=False) as (request, _):
            self.assertEqual(request("/health")[::2], (200, "healthy\n"))
            self.assertEqual(request("/rpc", READ)[2], "follower")
            self.assertEqual(request("/rpc", WRITE)[2], "leader")
            self.assertEqual(request("/rpc", [READ, WRITE])[2], "follower")

    def test_unreachable_is_a_gateway_error(self):
        with proxy(leader=9003) as (request, _):
            status, headers, _ = request("/rpc", WRITE)
            self.assertEqual(status, 502)
            self.assertNotIn("X-Sov-Error-Code", headers)


if __name__ == "__main__":
    unittest.main()
