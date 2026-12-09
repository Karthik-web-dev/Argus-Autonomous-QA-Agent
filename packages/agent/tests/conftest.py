"""Shared test setup. Runs before any test module imports argus."""

import os

# Keep the developer's real .env (model tiers, API keys) out of tests: argus.config skips
# load_dotenv when this is set, so tests see only the settings they set themselves.
os.environ["ARGUS_SKIP_DOTENV"] = "1"
