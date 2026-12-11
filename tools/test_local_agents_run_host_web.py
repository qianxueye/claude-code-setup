"""Tests for `local-agents-run.py run --host --web`; run: /usr/bin/python3 -m pytest -q test_local_agents_run_host_web.py"""
import argparse

import pytest

from test_local_agents_run_hosts import env  # noqa: F401


def ns(**kw):
    base = dict(repo="webapp", task="t1", model="m1", effort="medium", stall_sec=None, host="n1", web=False, android=False)
    base.update(kw)
    return argparse.Namespace(**base)


def test_a_web_run_installs_webui_and_serves_chromium_outside_the_sandbox(env):
    script = env.cl.run_script(env.cl.host_cfg("n1"), ns(web=True), "/home/u", "/home/u/runs/t1", "app")
    codex_at = script.index(" exec --json ")
    for step in ("npm ci", "playwright install chromium", "pw-browser-server.mjs", "export PW_TEST_CONNECT_WS_ENDPOINT"):
        assert script.index(step) < codex_at, step
    assert script.rindex('kill -TERM "$pwpid"') > codex_at


def test_a_plain_run_prepares_no_web_environment(env):
    script = env.cl.run_script(env.cl.host_cfg("n1"), ns(), "/home/u", "/home/u/runs/t1", "app")
    assert "npm ci" not in script and "PW_TEST_CONNECT_WS_ENDPOINT" not in script


def test_host_run_refuses_android_but_lets_web_through(env, monkeypatch):
    cl = env.cl
    refused = []

    def die(msg):
        refused.append(msg)
        raise SystemExit(2)

    class Reached(Exception):
        pass

    def host_cfg(name):
        raise Reached

    monkeypatch.setattr(cl, "die", die)
    monkeypatch.setattr(cl, "host_cfg", host_cfg)
    call = ("/r", "/t", None, None, None, "", None, "/t/task.md", "rid", [], "fix", False)
    with pytest.raises(Reached):
        cl.cmd_run_host(ns(web=True), {"repo": "/r"}, *call[1:])
    with pytest.raises(SystemExit):
        cl.cmd_run_host(ns(android=True), {"repo": "/r"}, *call[1:])
    assert len(refused) == 1 and "--android" in refused[0]


def test_a_web_run_installs_npm_dependencies_without_lifecycle_scripts(env):
    script = env.cl.run_script(env.cl.host_cfg("n1"), ns(web=True), "/home/u", "/home/u/runs/t1", "app")
    assert "npm ci --ignore-scripts" in script
