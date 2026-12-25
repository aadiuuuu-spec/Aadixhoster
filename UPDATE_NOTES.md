# Update notes — project dependency isolation

- Each uploaded Python project now gets its own `.venv` under its project directory.
- Project `requirements.txt` packages are installed with that venv's interpreter; the host bot's global Python packages are not modified.
- The dependency installer upgrades pip/setuptools/wheel in the project venv, prefers binary wheels, and has a targeted PyOpenSSL fallback for legacy build hooks that import `OpenSSL` during build setup.
- Missing imports discovered by the startup check are installed into the same project venv. Fixed the startup retry check to inspect the installer success boolean rather than treating its `(False, error)` tuple as truthy.
- Child-process environments remove common host credentials and Python/pip environment overrides. This is defense-in-depth, not a sandbox.
- Restored the configured support group defaults: `-1004445995145` and `https://t.me/Aadixbots`.
- Important limitation: venvs isolate dependencies, not OS permissions. Public untrusted code still requires isolated container/VM workers with strict resource and network policies.
