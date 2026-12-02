# Security policy

**English** · [Türkçe](SECURITY.tr.md)

## Reporting a vulnerability

If you find a security vulnerability, **do not open a public issue**. Report it privately with the
**Report a vulnerability** button on the repository's *Security* tab. These help:

- the affected version (`preflight --version`) and command (`check`, `ci`, `snapshot`, `rollback`, the Action),
- the smallest example that reproduces it (SQL, configuration, workflow),
- the possible impact (e.g. a write to production, reading row data, code execution in CI, a leaked secret).

The aim is to answer reports within a week. Details stay private until a fix is released.

## Supported versions

Only the latest `0.x` release (the `v0` tag) receives security fixes.

## Scope

These guarantees are in scope; anything that breaks one of them is a vulnerability:

- The tool **never writes** to the production database; its connections are read-only.
- **No row data** is read from production. The only exception is the `rollback` command, which runs
  only after explicit confirmation.
- In the shadow database, the analyzed SQL runs as a non-superuser role inside a restricted container.
- In the GitHub Action, inputs cannot be injected into scripts. The PR comment sanitizes untrusted input.

Details: [README — Security model](README.md#security-model) ([Türkçe](README.tr.md#güvenlik-modeli)).

## Supply chain

- Every third-party action in the Action and the workflows is pinned to a commit SHA.
- The Action's Python dependencies, including the build backend, are installed by hash
  (`requirements/`). Nothing is resolved from PyPI at run time.
- Releases are built automatically from the tag and get a Sigstore-signed build provenance
  attestation. To verify a wheel:
  `gh attestation verify sql_preflight-<version>-py3-none-any.whl --repo Zeynepkaya28/sql-preflight`
- Uploads to PyPI (once enabled) happen only when a release is published, after the release wheel's
  attestation is verified, without a token (trusted publishing, OIDC). The container image
  (`ghcr.io`) is also published with a signed provenance attestation; base images are pinned by
  digest and the image runs as a non-root user.
- Dependabot keeps pinned versions current. CodeQL scans the code on every push.
