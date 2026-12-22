"""
Tests for Local Non-Custodial Web UI (tests/test_web_ui.py)
Runs completely offline using mocked Hyperliquid fetchers and an ephemeral local port.
"""

import json
import threading
import urllib.error
import urllib.request

import pytest

import spot_grid_bot as SGB
import web_ui


def _fake_market_fetcher(coin: str, _base_url: str):
    if coin.upper().startswith("UNKNOWN"):
        raise ValueError(f"Spot pair '{coin}' not found")
    return {
        "coin": "@107",
        "base_name": "HYPE",
        "quote_name": "USDC",
        "sz_decimals": 2,
        "bid": 64.20,
        "ask": 64.40,
        "mid": 64.30,
    }


def _fake_builder_checker(builder: str, _base_url: str):
    return {
        "builder": builder.lower(),
        "abstraction_mode": "standard",
        "is_standard_mode": True,
        "perp_account_value": 102.50,
        "spot_usdc": 35.0,
        "has_min_perp_usdc": True,
        "eligible": True,
    }


@pytest.fixture
def live_ui_server(tmp_path, monkeypatch):
    monkeypatch.setenv("GRID_UI_QUIET", "1")
    state_file = tmp_path / "grid_state.json"
    server = web_ui.create_server(
        host="127.0.0.1",
        port=0,
        state_file=str(state_file),
        market_fetcher=_fake_market_fetcher,
        builder_checker=_fake_builder_checker,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", state_file
    server.shutdown()
    server.server_close()


def _http_get(url: str):
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read().decode("utf-8")


def test_dashboard_html_is_non_custodial_and_has_security_headers(live_ui_server):
    base_url, _ = live_ui_server
    status, headers, body = _http_get(f"{base_url}/")
    assert status == 200
    assert headers.get("X-Frame-Options") == "DENY"
    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert "Hyperliquid Spot Grid Bot" in body
    assert "Non-Custodial Guarantee" in body
    # Ensure no HTML input ever asks for private keys
    assert 'type="password"' not in body.lower()
    assert 'name="private_key"' not in body.lower()


def test_health_and_builder_and_market_endpoints(live_ui_server):
    base_url, _ = live_ui_server

    status, _, raw = _http_get(f"{base_url}/api/health")
    assert status == 200
    health = json.loads(raw)
    assert health["status"] == "ok"
    assert health["version"] == SGB.VERSION

    status, _, raw = _http_get(f"{base_url}/api/builder")
    assert status == 200
    builder = json.loads(raw)
    assert builder["eligible"] is True
    assert builder["perp_account_value"] == 102.50

    status, _, raw = _http_get(f"{base_url}/api/market?coin=HYPE/USDC")
    assert status == 200
    market = json.loads(raw)
    assert market["coin"] == "@107"
    assert market["mid"] == pytest.approx(64.30)
    assert market["spread_bps"] > 0

    status, _, raw = _http_get(f"{base_url}/api/market?coin=UNKNOWN/USDC")
    assert status == 400
    assert "not found" in json.loads(raw)["error"]


def test_plan_endpoint_live_and_validation_and_warnings(live_ui_server):
    base_url, _ = live_ui_server

    status, _, raw = _http_get(
        f"{base_url}/api/plan?coin=HYPE/USDC&lower=50&upper=80&grids=8&capital=120&mode=geometric&live=1"
    )
    assert status == 200
    data = json.loads(raw)
    assert data["canonical_coin"] == "@107"
    assert data["sz_decimals"] == 2
    assert data["current_price"] == pytest.approx(64.30)
    assert data["plan"]["below_min_notional"] is False
    assert data["metrics"]["level_count"] == 8
    assert data["warnings"] == []
    assert "--coin HYPE/USDC" in data["commands"]["run_cli"]
    assert "GRID_COIN=HYPE/USDC" in data["commands"]["docker_env"]

    # Low capital triggers $10 min notional warning
    status, _, raw = _http_get(
        f"{base_url}/api/plan?coin=HYPE/USDC&lower=50&upper=80&grids=8&capital=40&price=65"
    )
    assert status == 200
    low_cap = json.loads(raw)
    assert low_cap["plan"]["below_min_notional"] is True
    assert any("minimum order value" in w for w in low_cap["warnings"])

    # Invalid bounds return 400
    status, _, raw = _http_get(f"{base_url}/api/plan?lower=90&upper=80&grids=8&capital=120")
    assert status == 400
    assert "error" in json.loads(raw)

    # Unknown endpoint returns 404
    status, _, _ = _http_get(f"{base_url}/api/does-not-exist")
    assert status == 404


def test_state_endpoint_missing_and_populated(live_ui_server):
    base_url, state_file = live_ui_server

    status, _, raw = _http_get(f"{base_url}/api/state")
    assert status == 200
    missing = json.loads(raw)
    assert missing["exists"] is False

    state_file.write_text(
        json.dumps(
            {
                "coin": "@107",
                "base_name": "HYPE",
                "account": "0x1111111111111111111111111111111111111111",
                "capital": 150.0,
                "fee_bps": 5,
                "levels": [50.0, 60.0, 70.0, 80.0],
                "processed_tids": [101, 102, 103],
                "updated_at": "2026-12-21T20:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    status, _, raw = _http_get(f"{base_url}/api/state")
    assert status == 200
    populated = json.loads(raw)
    assert populated["exists"] is True
    assert populated["coin"] == "@107"
    assert populated["base_name"] == "HYPE"
    assert populated["account_masked"] == "0x1111...1111"
    assert populated["level_count"] == 4
    assert populated["processed_fills_count"] == 3
