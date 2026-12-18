# Zovereign website

A static, buildless landing page for Zovereign. Everything the site serves is
in `dist/`:

| File | Purpose |
| --- | --- |
| `dist/index.html` | The page, with its illustrations drawn as inline SVG. |
| `dist/styles.css` | All styles, including responsive layout and reduced-motion rules. |
| `dist/site.js` | Optional enhancements: copy buttons, install tabs, blueprint tracing and scroll reveals. |
| `dist/favicon.svg` | Site icon. |

There is no build step, package manifest or framework. The page works without
JavaScript: both the node and wallet instructions show in full and the FAQ uses native
`<details>`. Fonts come from
Google Fonts (Fraunces, Instrument Sans, JetBrains Mono), with system serif,
sans-serif and monospace fallbacks if they fail to load.

## Preview locally

Serve `dist/` with any static file server, for example:

```bash
python3 -m http.server --directory website/dist 8000
```

Then open <http://127.0.0.1:8000/>. Opening `dist/index.html` directly also
works, but browsers only allow the Clipboard API on secure origins (HTTPS or
`localhost`). On other origins the copy buttons fall back to
`document.execCommand('copy')`, or select the command so it can be copied
manually.

## Deploy

The public site is hosted on **[GitHub Pages](https://zcashlabs.github.io/zovereign/)**.
[The website workflow](../.github/workflows/website.yml) checks JavaScript,
uploads `website/dist/`, and deploys it whenever website files change on
`main`. It can also be run manually from the repository's Actions tab.
No hosting credentials or build step are needed.

All asset paths are relative, so the site works under GitHub Pages' `/zovereign/`
path. To use another static host, upload the contents of `dist/` and update the
canonical and Open Graph URLs in `index.html`.

## Editing guidelines

- Keep claims consistent with `README.md` and `docs/single-container.md`.
  Measured timings and byte counts in the performance breakdown are dated
  evidence from 3 December 2026 (Zakura 1.9.0 + ztreamer v0.2.0 on Linux AMD64).
  Mainnet NU8 (Zakura 1.10.0 + ztreamer v0.4.4) and private TLS were verified
  on Linux AMD64 on 18 December 2026. Present both as dated evidence, not live
  metrics or guarantees.
- Describe the published image as Linux AMD64/ARM64. macOS and Windows use
  Docker Desktop's Linux containers; Apple Silicon uses the native ARM64 image.
  Keep architecture selection automatic in commands. Both architectures have
  CI coverage, while full mainnet acceptance is verified on Linux AMD64 and
  pending on ARM64 and Docker Desktop. Link release information to the
  repository's Releases page.
- Don't describe the stack as trustless. Snapshot checksums protect
  integrity, not publisher authenticity.
- Never show `docker compose down -v` as an ordinary stop command. It
  deletes the persistent volume.
- The hero uses a simple inline SVG: one container holding the Zakura archive
  node and ztreamer, with a local wallet connected to ztreamer. Edit the SVG
  directly; its `.stack-*` styles use the page's colour and typography tokens.
  Keep snapshot bootstrap described accurately; the image does not rebuild
  historical state from genesis.
