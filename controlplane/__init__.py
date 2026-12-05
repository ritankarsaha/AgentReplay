"""AgentReplay control plane, built on the recorder/replay/test-gen loop.

Installing `pip install 'agentreplay[controlplane]'` provides `cryptography`
and the client-side governance modules packaged in the distribution wheel:
`controlplane.onboard`, `controlplane.client`, and `controlplane.govern`.

Demo, incident-pipeline, learning/scoreboard, and runner modules
(`controlplane.scripts`, `controlplane.demo`, `controlplane.incidents`,
`controlplane.learn`, `controlplane.transact`, `controlplane.world`) are
excluded from sdist/wheel and require a source checkout.
"""
