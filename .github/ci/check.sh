#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
#
# The checks a pull request must pass, run by .github/workflows/validate-kdcube-platform.yml
# and by `make check`, `make check-backend`, `make check-frontend`. (Root /scripts/ is gitignored,
# so the check lives here.)
#
#   .github/ci/check.sh backend    the service-free Python test suites
#   .github/ci/check.sh frontend   the chat web app's tests and type-checked build
#   .github/ci/check.sh all        both
#
# The backend expects the dependencies of app/ai-app/src/kdcube-ai-app/requirements-chat.txt
# (pytest, pytest-asyncio, connection-hub) and the frontend an `npm ci` in the web app.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SDK="$ROOT/app/ai-app/src/kdcube-ai-app"
WEB_APP="$ROOT/app/ai-app/ui/chat-web-app"

# Suites that need no PostgreSQL, Redis, network or credentials. A suite joins this list once it
# passes here; one that needs a service stays out until it has its own job.
BACKEND_SUITES=(
  kdcube_ai_app/storage/tests
  kdcube_ai_app/infra/redis/tests/test_factory.py
  kdcube_ai_app/infra/redis/tests/test_pool.py
  kdcube_ai_app/infra/redis/tests/test_health_pool.py
  kdcube_ai_app/infra/redis/tests/test_client_factory_integration.py
  kdcube_ai_app/infra/redis/tests/test_pubsub_close.py
  kdcube_ai_app/infra/redis/tests/test_observed_client.py
  kdcube_ai_app/infra/gateway/tests/test_config_async_pool.py
  kdcube_ai_app/infra/platform_settings/tests
  kdcube_ai_app/infra/secrets/tests/test_runtime_secrets_image.py
  kdcube_ai_app/apps/chat/tests/test_relay_pubsub_lifecycle.py
  kdcube_ai_app/apps/chat/tests/test_config_pubsub_lifecycle.py
  kdcube_ai_app/apps/chat/tests/test_config_plain_provider.py
  kdcube_ai_app/apps/chat/ingress/socketio/tests/test_live_lease.py
  kdcube_ai_app/apps/chat/ingress/socketio/tests/test_redis_bursts.py
  kdcube_ai_app/apps/chat/ingress/socketio/tests/test_data_bus_publish.py
  kdcube_ai_app/apps/chat/sdk/runtime/tests/data_bus/test_exact_delivery_settings.py
  kdcube_ai_app/apps/chat/sdk/runtime/tests/data_bus/test_exact_live_delivery.py
  kdcube_ai_app/apps/chat/sdk/runtime/tests/data_bus/test_exact_delivery_dispatch.py
  kdcube_ai_app/apps/chat/tests/test_processor.py
  kdcube_ai_app/apps/chat/tests/test_unresolved_names.py
  kdcube_ai_app/apps/chat/tests/test_no_product_names.py
  kdcube_ai_app/apps/chat/tests/test_secret_write_broadcast.py
  kdcube_ai_app/apps/chat/sdk/solutions/sites/tests/test_runtime.py
  kdcube_ai_app/apps/chat/sdk/solutions/sites/tests/test_catalog_convergence.py
  kdcube_ai_app/infra/plugin/tests/test_git_bundle_checkout.py
  kdcube_ai_app/infra/plugin/tests/test_git_bundle_process.py
  kdcube_ai_app/infra/plugin/tests/test_git_bundle_sparse.py
  kdcube_ai_app/infra/plugin/tests/test_git_bundle_locking.py
  kdcube_ai_app/infra/plugin/tests/test_git_bundle_invalidate.py
  kdcube_ai_app/infra/plugin/tests/test_bundle_git_path_derivation.py
  kdcube_ai_app/infra/plugin/tests/test_bundle_registry_runtime_ctx.py
  kdcube_ai_app/infra/plugin/tests/test_bundle_snapshot.py
  kdcube_ai_app/apps/chat/sdk/integrations/connection_hub/tests
)

# The sign-in tests import the running services' modules, which read the settings and set up logging once per
# process. Suites above count on doing that themselves, so these get a process of their own.
SIGN_IN_SUITES=(
  kdcube_ai_app/auth/tests
)

backend() {
  cd "$SDK"
  PYTHONPATH="$SDK${PYTHONPATH:+:$PYTHONPATH}" python - <<'PYORIGINS'
import sys
import redis
import app_foundation
import connection_hub
from kdcube_ai_app.infra.plugin import git_bundle
print("Python:", sys.executable)
print("Redis version:", redis.__version__)
print("KDCube Git source:", git_bundle.__file__)
print("App Foundation:", app_foundation.__file__)
print("Connection Hub:", connection_hub.__file__)
PYORIGINS
  PYTHONPATH="$SDK${PYTHONPATH:+:$PYTHONPATH}" python -m pytest -q -p no:cacheprovider "${BACKEND_SUITES[@]}"
  PYTHONPATH="$SDK${PYTHONPATH:+:$PYTHONPATH}" python -m pytest -q -p no:cacheprovider "${SIGN_IN_SUITES[@]}"
}

frontend() {
  cd "$WEB_APP"
  npm test
  npm run build
}

case "${1:-all}" in
  backend) backend ;;
  frontend) frontend ;;
  all) backend; frontend ;;
  *) echo "usage: $0 [backend|frontend|all]" >&2; exit 2 ;;
esac
