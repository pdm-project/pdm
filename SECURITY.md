# Security Policy

## Supported Versions

Use this section to tell people about which versions of your project are
currently being supported with security updates.

| Version | Supported          |
| ------- | ------------------ |
| Latest minor version   | :white_check_mark: |
| Otherwise   | :x:                |

## Attacker model

PDM is a Python package and dependency manager whose workflows assume trust in the
local project directory and Python environments it operates on. Running PDM against
an untrusted repository falls outside this trust boundary and should only be done
inside an isolated environment.

## Code execution

During normal operation, PDM invokes Python interpreters to inspect the runtime
environment and collect interpreter metadata. For example:

- PDM runs discovered or configured Python interpreters on the system to query
  metadata such as version, platform, and environment paths
- PDM may invoke a Python executable inside a project's virtual environment (such as
  `.venv/bin/python` or `.venv\Scripts\python.exe` on Windows) to probe interpreter
  metadata, including during read-only commands like `pdm info` or `pdm list` and
  even when the virtual environment has not been activated

These interpreter-probing behaviors are not considered vulnerabilities in PDM.

## Reporting a Vulnerability

If you discover a potential security vulnerability, we kindly request that you refrain from sharing the information publicly and report it to us directly. 
Please send an email to me@frostming.com with the following details:

- Description of the potential vulnerability.
- Steps to reproduce the issue (if applicable).
- Any relevant screenshots or logs.
- Your contact information for further communication.

Alternatively, you can [open a security advisory](https://github.com/pdm-project/pdm/security/advisories/new) on GitHub.

## Response Time

Upon receiving your report, the maintainers will acknowledge receipt of your vulnerability report within 2 business days.
We will then review the reported issue and strive to keep you informed about our progress towards resolving it.
You can expect an update from us at least every 5 days until the issue is resolved.

## Vulnerability Validation

The maintainers will assess the reported vulnerability and validate its existence. This process may involve a request for additional information from you.
If the vulnerability is confirmed, we will classify it based on its severity and potential impact.

If your reported vulnerability is validated and leads to a change in our systems, we will acknowledge your contribution in any public disclosure, unless you request anonymity.
Otherwise, if the reported issue is not accepted as a vulnerability, we will provide a detailed explanation as to why we believe it does not pose a risk to our systems or users.
We value all reports and encourage you to continue to report any potential vulnerabilities you may find in the future.
