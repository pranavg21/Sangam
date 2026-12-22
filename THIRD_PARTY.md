# Third-party notices

The application ships local copies of the following assets. Each retains its original notice and licence.

| Component | Used for | Notice |
| --- | --- | --- |
| [Inter](https://github.com/rsms/inter) | Application and walkthrough typography | [SIL Open Font License](static/fonts/LICENSE-Inter) |
| [Lucide](https://github.com/lucide-icons/lucide) | Interface icons | [ISC and upstream notices](static/icons/LICENSE-Lucide) |
| [Noto Sans](https://github.com/notofonts/latin-greek-cyrillic) | PDF Latin text and monetary amounts | [Distribution notice and licence](desk/fonts/LICENSE-Noto) |
| [Noto Sans Devanagari 2.006](https://github.com/notofonts/devanagari/releases/tag/NotoSansDevanagari-v2.006) | Shaped Devanagari text in PDFs | [SIL Open Font License](desk/fonts/LICENSE-Devanagari) |

The Devanagari faces come from the release archive's `googlefonts/ttf` directory. The regular and bold font files are unmodified. The walkthrough includes its own [Inter notice](docs/images/LICENSE-Inter).

The [runtime inventory](sbom.cdx.json) describes Python dependencies, including [Typst's Python binding](https://github.com/messense/typst-py) for local PDF layout and [uharfbuzz](https://github.com/harfbuzz/uharfbuzz) for font coverage checks. [uv.lock](uv.lock) also lists development dependencies. The regional files in `ops/certs` are public RDS trust bundles for certificate validation. Review the base operating system, package and container licences separately before redistribution.
