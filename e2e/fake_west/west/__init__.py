"""Stand-in for the real `west` used by the e2e tests (no Zephyr or SDK needed).

The extension only checks that `import west` works in the workspace venv, and
west-zed runs `python -m west ...`. This stub records every call in
`<topdir>/west-calls.jsonl` and fakes the build outputs west-zed reads.
"""
