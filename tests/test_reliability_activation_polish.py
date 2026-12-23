"""Offline coverage for ingress, the read-only walkthrough and widget embedding."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.config import Settings
from app.main import create_app
from app.ratelimit import extract_client_ip


FORM = {"source": "embed_widget", "external_id": "same-submission", "body": "Can we book a call?"}
ORIGIN = {"Origin": "https://example.invalid"}
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def service(tmp_path):
    def build(**options):
        settings = Settings(
            database_path=str(tmp_path / "store"),
            knowledge_base_dir=str(tmp_path / "kb"),
            trusted_proxy_cidrs="10.0.0.0/8,::1/128",
            public_workspace_signup=True,
            **options,
        )
        return create_app(settings=settings, start_worker=False)

    return build


def denied(response, scope):
    assert response.status_code == 429
    assert response.headers["x-ratelimit-scope"] == scope
    assert int(response.headers["retry-after"]) > 0


def cors(response):
    assert response.headers["access-control-allow-origin"] == "*"
    assert {"retry-after", "x-ratelimit-scope"} <= {
        field.strip().lower() for field in response.headers["access-control-expose-headers"].split(",")
    }


@pytest.mark.parametrize("rotating", [False, True])
def test_44_attempts_share_one_ip_window(service, rotating, caplog):
    app = service(trust_edge_ip_headers=True)
    peer = "10.0.1.5" if rotating else "192.0.2.5"
    with TestClient(app, client=(peer, 1234)) as first:
        second = TestClient(app, client=("10.0.2.9", 4321))
        path = first.post("/workspaces", json={"name": "Example"}).json()["intake_path"]
        cors(first.options(path, headers=ORIGIN))
        for i in range(44):
            client = second if rotating and i % 2 else first
            visitor = "203.0.113.50" if rotating else f"203.0.113.{i+1}"
            headers = {**ORIGIN, "CF-Connecting-IP": visitor, "X-Forwarded-For": f"198.51.100.{i+1}"}
            result = client.post(path, headers=headers, json=FORM)
            cors(result)
            if i < 30:
                assert result.status_code == 202
            else:
                denied(result, "ip")
        second.close()
    records = [json.loads(x.getMessage()) for x in caplog.records if x.name == "app.ratelimit"]
    assert len(records) == 14
    assert len({r["ip_hash"] for r in records}) == 1
    assert all(r["proxy_trusted"] is rotating and r["scope"] == "ip" for r in records)
    assert all(r["proxy_hops"] == int(rotating) for r in records)
    assert peer not in str(records) and "203.0.113." not in str(records)


def test_distinct_clients_and_spoofed_leftmost(service):
    with TestClient(service(), client=("10.0.1.5", 1234)) as client:
        for i in range(31):
            result = client.post("/w/default/intake", json=FORM, headers={
                "X-Forwarded-For": f"198.51.100.{i+1}, 203.0.113.50, 10.0.2.9",
                "CF-Connecting-IP": f"192.0.2.{i+1}",
            })
            if i < 30:
                assert result.status_code == 202
        denied(result, "ip")
        assert client.post("/w/default/intake", json=FORM, headers={
            "X-Forwarded-For": "203.0.113.51"
        }).status_code == 202


def test_workspace_budget_across_five_visitors(service):
    with TestClient(service(), client=("10.0.1.5", 1234)) as client:
        path = client.post("/workspaces", json={"name": "Studio"}).json()["intake_path"]
        for i in range(121):
            result = client.post(path, json=FORM, headers={"X-Forwarded-For": f"203.0.113.{1+i%5}"})
            if i < 120:
                assert result.status_code == 202
        denied(result, "workspace")


def test_workspace_signup_edge_precedence_and_fallback(service):
    app = service(trust_edge_ip_headers=True)
    with TestClient(app, client=("10.0.1.5", 1234)) as client:
        for i in range(6):
            result = client.post("/workspaces", json={"name": "Study"}, headers={
                "CF-Connecting-IP": "2001:db8::1", "True-Client-IP": f"192.0.2.{1+i}"
            })
            if i < 5:
                assert result.status_code == 201
        denied(result, "workspace_create")
        assert int(result.headers["retry-after"]) > 60
        def resolve(peer, edge, true, chain):
            return extract_client_ip(Request({
                "type": "http", "app": app, "client": (peer, 1234),
                "headers": [(b"cf-connecting-ip", edge), (b"true-client-ip", true),
                            (b"x-forwarded-for", chain)],
            }))
        assert resolve("192.0.2.10", b"1.1.1.1", b"8.8.8.8", b"203.0.113.50") == "192.0.2.10"
        assert resolve("::1", b"bad", b"203.0.113.1", b"192.0.2.1") == "203.0.113.1"
        assert resolve("::1", b"", b"", b"1.1.1.1, 203.0.113.50") == "203.0.113.50"
        assert resolve("::1", b"", b"", b"10.1.1.1, 10.2.2.2") == "10.1.1.1"
        assert resolve("::1", b"", b"", b"junk") == "::1"


def test_legacy_intake_cors_and_retry(service):
    with TestClient(service(rate_limit_intake_per_min=1)) as client:
        path = "/webhooks/intake"
        cors(client.options(path, headers=ORIGIN))
        accepted = client.post(path, json=FORM, headers=ORIGIN)
        assert accepted.status_code == 202
        cors(accepted)
        blocked = client.post(path, json=FORM, headers=ORIGIN)
        denied(blocked, "ip")
        cors(blocked)


def test_widget_styles_and_retry_contract(service):
    with TestClient(service()) as client:
        css = client.get("/widget.css")
        assert css.status_code == 200
        assert css.headers["content-type"] == "text/css; charset=utf-8"
        assert css.headers["access-control-allow-origin"] == "*"
        assert ":host" in css.text and ".sp-trigger" in css.text
        js = client.get("/widget.js").text
        assert not re.search(r"""createElement\(['"]style['"]\)|\.style\.""", js)
        assert 'createElement("link")' in js and "data-css-url" in js
        assert "res.status === 429" in js and 'get("Retry-After")' in js


def test_restricted_proxy_defaults_and_blueprint():
    assert Settings().trusted_proxy_cidrs == "127.0.0.1/32,::1/128"
    assert not Settings().trust_edge_ip_headers
    blueprint = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "TRUSTED_PROXY_CIDRS" in blueprint and "100.64.0.0/10" in blueprint
    assert re.search(r'TRUST_EDGE_IP_HEADERS\s+value: "true"', blueprint)
    image = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FORWARDED_ALLOW_IPS:-127.0.0.1" in image
    assert "*" not in next(line for line in image.splitlines() if "--forwarded-allow-ips" in line)


def test_pages_strict_csp_and_embedded_is_display_only(service):
    with TestClient(service(public_sandbox_readonly=True)) as client:
        for path in ("/", "/app", "/widget/demo", "/widget/demo?embedded=1"):
            result = client.get(path)
            assert result.status_code == 200
            policy = result.headers["content-security-policy"]
            assert "script-src 'self'" in policy and "style-src 'self'" in policy
            assert "unsafe-inline" not in policy
            assert not re.search(r"<script(?![^>]*\bsrc=)|<style\b|\s(?:on\w+|style)\s*=", result.text, re.I)
            if path.startswith("/widget"):
                assert "frame-ancestors 'self'" in policy
                assert 'data-preview="true"' in result.text
                assert ('widget-demo-body widget-embedded' in result.text) == ("embedded=1" in path)
        private = client.get("/widget/demo?workspace_id=ws_studio&embedded=1").text
        assert 'data-preview="false"' in private and '/w/ws_studio/intake' in private
        css = client.get("/ui/styles.css").text
        assert ".widget-embedded .widget-demo-card" in css
        assert not re.search(r"^\s*\.widget-demo-card\s*\{\s*display:\s*none", css, re.M)


def test_public_examples_cannot_write_and_copy_matches_controls(service):
    with TestClient(service(public_sandbox_readonly=True, sandbox_autoseed=True,
                            admin_api_key="local-test-admin")) as client:
        path = "/inbox?status=needs_approval"
        item = client.get(path).json()["items"][0]
        url = "/events/" + item["event_id"]
        detail = client.get(url).json()
        assert detail["action_options"]
        for action in ("approve", "reject"):
            result = client.post(url + "/" + action, json={"review_version": detail["event"]["review_version"]})
            assert result.status_code == 403
        assert client.post("/w/default/intake?embedded=1", json=FORM).status_code == 403
        assert client.get(url).json() == detail
        assert "Review a sample reply" in client.get("/").text
        assert "Preview supported AI providers here." in client.get("/app").text
        js = client.get("/ui/app.js").text
        assert "Relevant passage from your knowledge base" in js and '"Match "' not in js
        assert 'ev.intent === "spam" && ev.status === "processed"' in js
