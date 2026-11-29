# Project engineering

- Keep kernel, vendor module and device tree changes focused on Xaga. Follow the surrounding Linux kernel and subsystem style.
- Preserve the existing build entry points and image layouts. Use 6.12 modules with the 6.12 kernel.
- Keep the legacy DTBO compatibility base separate from the normal DTB and overlay. Preserve provider relationships and security settings.
- Use descriptive names and straightforward control flow. Reuse existing scripts and explain non-obvious decisions in short comments.
- Put project regression tests under `tests/` by subsystem. Run focused tests for the affected tooling and avoid full kernel builds unless requested.
- Keep device-specific firmware and generated images out of commits unless explicitly requested. Never flash a device without authorization.
- Use `git commit -s` for DCO sign-off. Follow the existing commit message style.
- When a change includes tests, create two commits when requested to commit. Put implementation and required build changes first, then tests and supporting documentation.
