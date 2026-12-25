import re

import agentreplay

# Built-in profile: masks known field names AND scans free text for emails,
# phone numbers, card numbers, API keys, JWTs and IBANs.
standard = agentreplay.create_redactor(profile="standard")
print(standard({"input": {"note": "reach me at alice@example.com"}}))

# Tokenize: the same value always maps to the same token inside a run, so
# distinct values stay distinguishable and replay fingerprints stay stable.
tokenizing = agentreplay.create_redactor(
    profile="strict",
    tokenize=True,
    salt="per-run-secret",
    custom_rules=[agentreplay.CustomRule("ticket", re.compile(r"PROJ-\d+"), "[TICKET]")],
)
masked = tokenizing({"input": {"note": "see PROJ-123, ssn 123-45-6789"}})
print(masked)
assert "123-45-6789" not in str(masked)
assert "PROJ-123" not in str(masked)

# Check a payload for anything that slipped through.
findings = agentreplay.scan_payload({"note": "reach me at alice@example.com"})
print([(f.path, f.detector) for f in findings])
assert findings and findings[0].detector == "email"
