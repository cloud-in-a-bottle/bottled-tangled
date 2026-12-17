import stat
import subprocess
from pathlib import Path

import requests
from conftest import OWNER_DID, knot_hostname, poll, ssh_host_keys, wait_for_knot, websocket_upgrade_status
from openhost_test_harness import OpenhostStack
from playwright.sync_api import Page, expect


def test_anonymous_visitors_reach_the_knot_but_cannot_configure_it(stack: OpenhostStack) -> None:
    """public_paths = ["/"]: git/XRPC clients reach the knot anonymously, but only the owner can set its owner DID."""
    page = poll(
        stack,
        "anonymous GET / did not serve the app's setup page",
        lambda: requests.get(f"{stack.url}/", headers={"Accept": "text/html"}, timeout=30),
        lambda r: r.status_code == 200 and r.url.startswith(stack.url),
    )
    assert "not yet configured" in page.text and "<form" not in page.text, page.text[:1000]

    forged = requests.post(
        f"{stack.url}/_openhost/set-owner",
        data={"did": OWNER_DID},
        headers={"X-OpenHost-Is-Owner": "true"},
        timeout=30,
    )
    assert forged.status_code == 403, f"anonymous set-owner: {forged.status_code}: {forged.text[:300]}"
    assert not (stack.data_dir / "owner-did").exists(), "anonymous set-owner wrote the owner DID"


def test_owner_sets_the_did_and_the_knot_starts(stack: OpenhostStack, page: Page, tmp_path: Path) -> None:
    """The owner gets the setup form (greeted by their platform username); saving a DID starts the knot as that owner."""
    setup = stack.owner_session.get(f"{stack.url}/", headers={"Accept": "text/html"}, timeout=30)
    assert setup.status_code == 200, f"owner GET /: {setup.status_code}: {setup.text[:300]}"
    assert f"Signed in as <b>{stack.owner_username}</b>" in setup.text and "/_openhost/set-owner" in setup.text, (
        setup.text[:1000]
    )

    stack.playwright_login(page)
    page.goto(stack.url)
    page.get_by_label("Owner DID").fill("not-a-did")
    page.get_by_role("button", name="Save & start knot").click()
    expect(page.locator("body")).to_contain_text("valid DID")
    page.screenshot(path=tmp_path / "invalid.png")
    assert not (stack.data_dir / "owner-did").exists()
    page.get_by_label("Owner DID").fill(OWNER_DID)
    page.get_by_role("button", name="Save & start knot").click()
    expect(page.locator("h1")).to_contain_text("Owner DID saved")
    page.screenshot(path=tmp_path / "saved.png")

    # The proxy exits so the container restarts with the DID, and the knot starts.
    wait_for_knot(stack)
    home = page.goto(stack.url)
    assert home and home.ok
    expect(page.locator("form[action='/_openhost/set-owner']")).to_have_count(0)
    page.screenshot(path=tmp_path / "home.png")

    # The knot runs with the saved DID as its owner (no public XRPC reports it since v1.20.0).
    config = subprocess.run(
        ["podman", "exec", stack.container_name, "cat", "/etc/knot/config.toml"], capture_output=True, text=True
    ).stdout
    assert f'admins = ["{OWNER_DID}"]' in config, config

    # The knot's identity comes from the zone, and its required contact email from the platform owner and zone.
    zone_host = stack.zone_domain.split(":")[0]
    described = requests.get(f"{stack.url}/xrpc/org.tangled.knot.describeKnot", timeout=30)
    assert described.status_code == 200, f"{described.status_code}: {described.text[:300]}"
    assert described.json()["did"] == f"did:web:{knot_hostname(stack)}", described.text[:500]
    assert described.json()["contact"]["email"] == f"{stack.owner_username}@{zone_host}", described.text[:500]

    # Federation (the AppView, other knots, indexers) and git clients call these anonymously.
    for path in ("/xrpc/_health", "/"):
        public = requests.get(f"{stack.url}{path}", allow_redirects=False, timeout=30)
        assert public.status_code == 200 and "set-owner" not in public.text, (
            f"anonymous GET {path} on the running knot: {public.status_code}: {public.text[:500]}"
        )
    # The event stream moved from /events to subscribeRepos in v1.20.0; the proxy tunnels the WebSocket.
    status = websocket_upgrade_status(stack, "/xrpc/com.atproto.sync.subscribeRepos")
    assert status.startswith("HTTP/1.1 101"), status

    # The knot serves SSH itself on the manifest's host port.
    assert "ssh-ed25519" in ssh_host_keys(), stack.app_logs()[-5000:]

    # Owner identity, the knot's state and its master key live in the app data dir, so they survive redeploys.
    assert (stack.data_dir / "owner-did").read_text().strip() == OWNER_DID
    assert (stack.data_dir / "knot" / "repos").is_dir(), sorted(p.name for p in (stack.data_dir / "knot").iterdir())
    master_key = stack.data_dir / "knot-master-key"
    assert stat.S_IMODE(master_key.stat().st_mode) == 0o600, oct(master_key.stat().st_mode)
    assert not (stack.data_dir / "go-knot-backup").exists(), "a fresh install made a migration backup"

    # Never silently regenerate the master key for an existing store.
    assert (stack.data_dir / "knot" / "sealed-keys").exists()
    backup = master_key.with_suffix(".backup")
    original_host_key = ssh_host_keys()
    master_key.rename(backup)
    try:
        subprocess.run(["podman", "restart", stack.container_name], check=True)
        poll(
            stack,
            "missing master key did not block startup",
            lambda: stack.owner_session.get(stack.url, timeout=15),
            lambda r: r.status_code == 503 and "Restore the master key" in r.text,
            timeout=60,
        )
        page.goto(stack.url)
        expect(page.locator("body")).to_contain_text("Restore the master key")
        page.screenshot(path=tmp_path / "blocked.png")
        public = requests.get(stack.url, headers={"X-OpenHost-Is-Owner": "true"}, timeout=15)
        assert public.status_code == 503 and "master key" not in public.text
        assert not master_key.exists()
    finally:
        backup.rename(master_key)
        subprocess.run(["podman", "restart", stack.container_name], check=True)
    wait_for_knot(stack)
    assert ssh_host_keys() == original_host_key
