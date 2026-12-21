import base64
import importlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def native_panel(tmp_path, monkeypatch):
    home = tmp_path / "nodelite-home"
    (home / "bin").mkdir(parents=True)
    # create() only checks that the component exists; service control is stubbed.
    (home / "bin" / "tsubasa-tun").write_text("#!/bin/sh\n")
    (home / "bin" / "tsubasa-tun").chmod(0o755)
    # x25519() shells out to `xray x25519` for REALITY keys; stub its output.
    (home / "bin" / "xray").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "x25519" ]; then\n'
        '  echo "PrivateKey: MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE"\n'
        '  echo "Password: MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE"\n'
        "fi\n"
        "exit 0\n"
    )
    (home / "bin" / "xray").chmod(0o755)
    monkeypatch.setenv("ADMIN_USER", "test-admin")
    monkeypatch.setenv("ADMIN_" + "PASSWORD", "correct-horse")
    monkeypatch.setenv("APP_" + "SECRET", "test-signing-value")
    monkeypatch.setenv("PUBLIC_HOST", "node.example.test")
    monkeypatch.setenv("RUNTIME_BACKEND", "native")
    monkeypatch.setenv("NODELITE_HOME", str(home))
    monkeypatch.setenv("DB_PATH", str(home / "data" / "panel.db"))
    monkeypatch.setenv("XRAY_CONFIG_PATH", str(home / "xray-config" / "config.json"))
    monkeypatch.setenv("NETGUARD_REQUIRED", "0")
    monkeypatch.setenv("BACKGROUND_INTERVAL_SECONDS", "3600")
    sys.modules.pop("app.main", None)
    module = importlib.import_module("app.main")
    module.init_db()
    calls = []
    monkeypatch.setattr(module, "_systemctl", lambda action, service, **kw: calls.append((action, service)) or "active")
    monkeypatch.setattr(module, "validate_native_xray_config", lambda: None)
    monkeypatch.setattr(module, "query_xray_stats", lambda: {})
    with TestClient(module.app) as client:
        yield module, client, calls, home
    module.STOP_EVENT.set()


def login(client):
    return client.post(
        "/login",
        data={"username": "test-admin", "password": "correct-horse"},
        follow_redirects=False,
    )


def create_tsubasa(client, name="叠加-01", **extra):
    body = {"name": name, "protocol": "tsubasa",
            "server_name": "www.debian.org", "destination": "www.debian.org:443"}
    body.update(extra)
    return client.post("/api/nodes", json=body)


def test_create_tsubasa_node_renders_gateway_configs(native_panel):
    module, client, calls, home = native_panel
    login(client)
    response = create_tsubasa(client)
    assert response.status_code == 201, response.text
    node = response.json()
    assert node["protocol"] == "tsubasa"
    assert node["config"]["tun_ip"] == "10.9.0.2"
    assert node["config"]["tsubasa_password"]
    # 分享链接指向隧道网关地址，而不是公网地址
    assert node["link"].startswith("vless://")
    assert "@10.9.0.1:" in node["link"]
    info = node["tsubasa"]
    assert info["server"] == "node.example.test"
    assert info["listen_port"] == 15300
    assert info["tun_ip"] == "10.9.0.2"
    assert 'exits = ["nodelite=node.example.test:15300"]' in info["yamabiko"]
    assert 'tun-addr = "10.9.0.2/24"' in info["yamabiko"]
    # look quic 伪装两端一致：客户端片段带 look/look-name，且不再有 obfs 段
    assert 'look = "quic"' in info["yamabiko"]
    assert 'look-name = "www.microsoft.com"' in info["yamabiko"]
    assert "[obfs]" not in info["yamabiko"]
    # 网关配置已生成
    exit_toml = (home / "tsubasa" / "exit.toml").read_text(encoding="utf-8")
    assert 'mode = "server"' in exit_toml
    assert 'listen = ":15300-15307"' in exit_toml
    assert 'tun-addr = "10.9.0.1/24"' in exit_toml
    assert 'look = "quic"' in exit_toml
    assert 'look-site = "www.microsoft.com:443"' in exit_toml
    assert "obfs" not in exit_toml
    peers = (home / "tsubasa" / "peers.toml").read_text(encoding="utf-8")
    assert f"[node-{node['id']}]" in peers
    assert f'password = "{node["config"]["tsubasa_password"]}"' in peers
    assert 'ips = ["10.9.0.2"]' in peers
    # Xray 入站：协议是 vless，只监听隧道地址
    xray_config = json.loads((home / "xray-config" / "config.json").read_text(encoding="utf-8"))
    inbound = next(item for item in xray_config["inbounds"] if item["tag"] == f"node-{node['id']}")
    assert inbound["protocol"] == "vless"
    assert inbound["listen"] == "10.9.0.1"
    assert inbound["streamSettings"]["security"] == "reality"
    # 网关服务被重启过
    assert ("restart", module.TSUBASA_SERVICE) in calls


def test_second_node_gets_next_tun_ip_and_disable_removes_peer(native_panel):
    module, client, calls, home = native_panel
    login(client)
    first = create_tsubasa(client, "叠加-A").json()
    second = create_tsubasa(client, "叠加-B").json()
    assert first["config"]["tun_ip"] == "10.9.0.2"
    assert second["config"]["tun_ip"] == "10.9.0.3"
    peers_path = home / "tsubasa" / "peers.toml"
    assert f"[node-{second['id']}]" in peers_path.read_text(encoding="utf-8")
    response = client.post(f"/api/nodes/{second['id']}/toggle")
    assert response.status_code == 200
    peers = peers_path.read_text(encoding="utf-8")
    assert f"[node-{second['id']}]" not in peers
    assert f"[node-{first['id']}]" in peers
    response = client.delete(f"/api/nodes/{first['id']}")
    assert response.status_code == 204
    assert f"[node-{first['id']}]" not in peers_path.read_text(encoding="utf-8")


def test_tsubasa_device_limit_rejected(native_panel):
    module, client, calls, home = native_panel
    login(client)
    response = create_tsubasa(client, max_devices=3)
    assert response.status_code == 422
    assert "设备数" in response.json()["detail"]


def test_tsubasa_subscription_formats(native_panel):
    module, client, calls, home = native_panel
    login(client)
    node = create_tsubasa(client).json()
    token = node["sub_token"]
    raw = client.get(f"/sub/{token}")
    assert raw.status_code == 200
    links = base64.b64decode(raw.text).decode()
    assert "@10.9.0.1:" in links
    clash = client.get(f"/sub/{token}", params={"target": "clash"})
    assert clash.status_code == 200
    assert "proxies: []" in clash.text
    singbox = client.get(f"/sub/{token}", params={"target": "singbox"})
    assert singbox.status_code == 200
    outbounds = json.loads(singbox.text)["outbounds"]
    assert [item["type"] for item in outbounds] == ["selector", "direct"]


def test_allocate_tun_ip_cap(native_panel):
    module, client, calls, home = native_panel
    db = sqlite3.connect(home / "data" / "panel.db")
    for index in range(module.TSUBASA_MAX_CLIENTS):
        db.execute(
            "INSERT INTO nodes(name, protocol, port, config, created_at, sub_token) VALUES(?,?,?,?,?,?)",
            (f"n{index}", "tsubasa", 30000 + index,
             json.dumps({"tun_ip": f"10.9.0.{index + 2}"}), 1, f"tok{index}"),
        )
    db.commit()
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as excinfo:
        module.allocate_tun_ip(db)
    assert excinfo.value.status_code == 422
    db.close()


def test_vless_inbound_stays_public(native_panel):
    module, client, calls, home = native_panel
    login(client)
    response = client.post("/api/nodes", json={
        "name": "普通节点", "protocol": "vless",
        "server_name": "www.debian.org", "destination": "www.debian.org:443",
    })
    assert response.status_code == 201, response.text
    node = response.json()
    xray_config = json.loads((home / "xray-config" / "config.json").read_text(encoding="utf-8"))
    inbound = next(item for item in xray_config["inbounds"] if item["tag"] == f"node-{node['id']}")
    assert inbound["listen"] == "0.0.0.0"
    assert "tsubasa" not in node
