# Third-party software in the downloaded app

OS Sync itself is under the MIT licence (`LICENSE`). The downloaded app also carries
its own copy of Python, so that it runs on any Apple silicon Mac:

- **CPython 3.13.18**, under the Python Software Foundation License.
- Built by **python-build-standalone** (https://github.com/astral-sh/python-build-standalone),
  release 20261215, file `cpython-3.13.18+20261215-aarch64-apple-darwin-install_only_stripped.tar.gz`
  (SHA-256 `d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8`).
  Its build scripts are under the Mozilla Public License 2.0; the app contains none of them.
- Libraries built into that Python, among them **OpenSSL 3.5** (Apache License 2.0) and
  **SQLite 3.55** (public domain).

The full licence texts, as python-build-standalone ships them, are in the app at
`Contents/Resources/python-licenses/` and in this repository at `mac/python-licenses/`.
The app removes the parts of Python it never uses (Tk/Tcl, IDLE, pip, headers).
