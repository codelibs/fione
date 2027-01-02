# Security Policy

## Supported versions

Security fixes are delivered in new releases of Fione 20. Earlier versions (14.x and before) are
no longer maintained.

## Reporting a vulnerability

Please do not report security vulnerabilities in a public issue, a pull request or the forum.

Report them privately through GitHub: open the
[Security tab of this repository](https://github.com/codelibs/fione/security) and select
**Report a vulnerability**.

Please include:

- the affected Fione version and how it is deployed;
- a description of the problem and its impact;
- steps to reproduce it, or a proof of concept;
- any configuration needed to trigger it.

Please give us a reasonable time to investigate and release a fix before disclosing the problem
publicly.

A model file runs code when it is loaded, so importing models is limited to administrators; see
[known limitations](docs/known-limitations.md).
