# Libraries bundled for the rendering browser

The rendering tools load these into their headless browser from this folder, through the request
policy (`../request_policy.py`), under the reserved origin `https://kdcube-render-assets.invalid/`.
That origin never resolves: the policy answers its requests from these files, so a rendered page
makes no network request.

| Library | Version | License | Source | Files kept |
| --- | --- | --- | --- | --- |
| Mermaid | 11.3.0 | MIT (`mermaid/11.3.0/LICENSE`) | npm `mermaid@11.3.0` | `dist/mermaid.min.js` |
| MathJax | 3.2.2 | Apache-2.0 (`mathjax/3.2.2/LICENSE`) | npm `mathjax@3.2.2` | `es5/tex-chtml.js`, `es5/output/chtml/fonts/woff-v2/*.woff`, `es5/input/tex/extensions/*.js` |

Each tarball was checked against the `dist.integrity` the npm registry publishes for that version:

- `mermaid@11.3.0`: `https://registry.npmjs.org/mermaid/-/mermaid-11.3.0.tgz`
- `mathjax@3.2.2`: `https://registry.npmjs.org/mathjax/-/mathjax-3.2.2.tgz`

sha256 of the main files as kept here:

- `mermaid/11.3.0/mermaid.min.js`: `0d2b6f2361e7e0ce466a6ed458e03daa5584b42ef6926c3beb62eb64670ca261`
- `mathjax/3.2.2/es5/tex-chtml.js`: `0a6ded5abbce13331658dd239f34382abd06492c74b71b61e8caa8112ec55fa5`

MathJax finds its fonts relative to its script (`[mathjax]/output/chtml/fonts/woff-v2`), and loads
TeX extensions on demand from `[mathjax]/input/tex/extensions/` (for example `\boldsymbol`,
`\cancel`, `\ce`, `\color`, and anything named by `\require`). All 35 extension files of the
release are kept: a missing one makes MathJax's startup fail and leaves every formula on the page
untypeset. So the folder layout under `mathjax/3.2.2/es5/` must stay as it is, and an update keeps
the whole `input/tex/extensions/` folder.

To update a library: download the new tarball from the registry, check its `dist.integrity`, copy
only the files listed above into a new version folder, update the URL constant in
`request_policy.py` (`MERMAID_URL`, `MATHJAX_URL`), this table and the hashes, and remove the old
version folder.
