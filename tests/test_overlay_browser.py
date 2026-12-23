"""Overlays must survive a missing/mismatched Playwright browser (fresh install or package upgrade)."""
import pytest

pytest.importorskip("playwright")
from claudio.motion import browser

MISSING = RuntimeError("BrowserType.launch: Executable doesn't exist at /x/chrome-headless-shell")


@pytest.fixture
def machine(monkeypatch):
    """Simulated machine: which browsers exist and whether the download works."""
    m = {"have": set(), "online": True, "installs": 0}

    def probe(kw):
        if kw.get("channel", "playwright") not in m["have"]:
            raise MISSING

    def install():
        m["installs"] += 1
        if not m["online"]:
            return "sem internet"
        m["have"].add("playwright")
        return None

    monkeypatch.setattr(browser, "_ready", None)
    monkeypatch.setattr(browser, "_probe", probe)
    monkeypatch.setattr(browser, "_install", install)
    return m


def test_downloads_matching_browser_once(machine):
    assert "channel" not in browser.launch_options()
    browser.launch_options()
    assert machine["installs"] == 1


def test_no_download_when_already_installed(machine):
    machine["have"].add("playwright")
    browser.launch_options()
    assert machine["installs"] == 0


@pytest.mark.parametrize("channel", ["chrome", "msedge"])
def test_offline_falls_back_to_system_browser(machine, channel):
    machine.update(online=False, have={channel})
    assert browser.launch_options()["channel"] == channel


def test_offline_without_any_browser_says_what_to_run(machine):
    machine["online"] = False
    with pytest.raises(RuntimeError, match="sem internet.*playwright install --only-shell chromium"):
        browser.launch_options()


def test_doctor_never_downloads_nor_blocks_the_later_download(machine):
    machine["have"].add("chrome")
    assert browser.status()["browser"] == "chrome"
    assert machine["installs"] == 0
    assert "channel" not in browser.launch_options()


def test_other_launch_errors_are_not_hidden(machine, monkeypatch):
    def crash(kw):
        raise RuntimeError("Target closed: crashed")
    monkeypatch.setattr(browser, "_probe", crash)
    with pytest.raises(RuntimeError, match="crashed"):
        browser.launch_options()
    assert machine["installs"] == 0


async def test_probe_works_inside_the_servers_asyncio_loop():
    """Real Playwright: only a missing browser is tolerated, never 'Sync API inside the asyncio loop'."""
    try:
        browser._probe({"args": []})
    except Exception as exc:
        assert browser._missing(exc), exc
