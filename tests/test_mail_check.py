import json
import smtplib
import ssl

from records_hawk import cli, mail_check
from records_hawk.config import Config

SECRET = "s3cret-pw"
FULL = {"RH_SMTP_HOST": "smtp.example.test", "RH_SMTP_USER": "me@example.test", "RH_SMTP_PASSWORD": SECRET,
        "RH_MAIL_FROM": "me@example.test", "RH_IMAP_HOST": "imap.example.test", "RH_IMAP_USER": "me@example.test",
        "RH_IMAP_PASSWORD": SECRET, "RH_IMAP_MAILBOX": "Private Box"}


def cfg(tmp_path, **env):
    return Config.from_env(env, data_dir=tmp_path / "d")


class FakeSMTP:
    def __init__(self, login_exc=None):
        self.calls, self.login_exc = [], login_exc

    def login(self, u, p):
        self.calls.append("login")
        if self.login_exc:
            raise self.login_exc

    def __getattr__(self, name):  # mail/rcpt/data/sendmail would be recorded and fail the test
        def f(*a, **k):
            self.calls.append(name)
            return (250, b"")
        return f


class FakeIMAP:
    def __init__(self, typ="OK"):
        self.calls, self.typ = [], typ

    def login(self, u, p):
        self.calls.append("login")

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", readonly))
        return self.typ, [b"0"]

    def __getattr__(self, name):
        def f(*a, **k):
            self.calls.append(name)
            return ("OK", [])
        return f


def test_offline_partial_does_not_touch_disk(tmp_path):
    c = cfg(tmp_path, RH_SMTP_HOST="smtp.example.test", RH_SMTP_PASSWORD=SECRET)
    r = mail_check.check(c)
    assert not r["ok"]
    assert r["transports"]["smtp"]["kind"] == "incomplete"
    assert set(r["transports"]["smtp"]["missing"]) == {"RH_SMTP_USER", "RH_MAIL_FROM"}
    assert r["transports"]["imap"]["status"] == "absent"
    assert not (tmp_path / "d").exists()


def test_offline_all_with_one_absent_ok_but_explicit_fails(tmp_path):
    env = {k: v for k, v in FULL.items() if k.startswith(("RH_SMTP", "RH_MAIL"))}
    c = cfg(tmp_path, **env)
    assert mail_check.check(c)["ok"]
    r = mail_check.check(c, transport="imap")
    assert not r["ok"] and r["transports"]["imap"]["kind"] == "incomplete"


def test_invalid_port(tmp_path):
    c = cfg(tmp_path, **FULL, RH_IMAP_PORT="70000")
    assert mail_check.check(c, transport="imap")["transports"]["imap"]["kind"] == "port"


def test_smtp_sandbox_login_only_no_envelope(tmp_path):
    fake = FakeSMTP()
    r = mail_check.check(cfg(tmp_path, **FULL), "smtp", connect=True, smtp_factory=lambda c: fake)
    assert r["ok"] and r["transports"]["smtp"]["mail_mode"] == "sandbox"
    assert "sandbox" in r["transports"]["smtp"]["note"]
    assert fake.calls == ["login", "quit"]


def test_imap_readonly_examine_and_closed(tmp_path):
    fake = FakeIMAP()
    r = mail_check.check(cfg(tmp_path, **FULL), "imap", connect=True, imap_factory=lambda c: fake)
    assert r["ok"]
    assert fake.calls == ["login", ("select", True), "logout"]


def test_imap_mailbox_failure(tmp_path):
    fake = FakeIMAP(typ="NO")
    r = mail_check.check(cfg(tmp_path, **FULL), "imap", connect=True, imap_factory=lambda c: fake)
    assert r["transports"]["imap"]["kind"] == "mailbox" and "logout" in fake.calls


def test_errors_are_redacted_and_classified(tmp_path):
    leak = f"535 bad creds for me@example.test pw={SECRET} Private Box"
    fake = FakeSMTP(login_exc=smtplib.SMTPAuthenticationError(535, leak.encode()))
    r = mail_check.check(cfg(tmp_path, **FULL), connect=True, smtp_factory=lambda c: fake,
                         imap_factory=lambda c: (_ for _ in ()).throw(ssl.SSLError(leak)))
    assert r["transports"]["smtp"]["kind"] == "auth" and "quit" in fake.calls
    assert r["transports"]["imap"]["kind"] == "tls"
    text = json.dumps(r)
    for s in (SECRET, "me@example.test", "Private Box", "535", "example.test"):
        assert s not in text


def test_cli_failure_exit_and_no_secrets(tmp_path, monkeypatch, capsys):
    for k in list(FULL) + ["RH_MAIL_MODE", "RH_DATA_DIR"]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RH_SMTP_PASSWORD", SECRET)
    monkeypatch.setenv("RH_SMTP_USER", "me@example.test")
    assert cli.main(["--data-dir", str(tmp_path / "d"), "mail-check", "--transport", "smtp"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "RH_SMTP_HOST" in out and SECRET not in out and "me@example.test" not in out
    assert not (tmp_path / "d").exists()
    monkeypatch.setenv("RH_SMTP_PORT", "abc")
    assert cli.main(["--data-dir", str(tmp_path / "d"), "mail-check", "--json"]) == 1
