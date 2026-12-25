# Local Packaging Tool (`tools/fnpack`)

The official fnOS packaging binary `fnpack` is excluded from Git via `.gitignore` to keep third-party binaries out of the source repository (GitHub Actions downloads the Linux `fnpack` CLI automatically during CI and Release builds).

For local `.fpk` builds on your Mac or Linux workstation, download the matching binary from the official fnOS Developer Portal:
https://developer.fnnas.com/docs/cli/fnpack/

Save it as `tools/fnpack` (or `/usr/local/bin/fnpack`) and make it executable:

```bash
chmod +x tools/fnpack
./build_fpk.sh
```
