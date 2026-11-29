#!/bin/sh
# Start Fione: make the temp dir on the data volume, create the S3 bucket on first start
# (when the storage is S3), then serve with uvicorn. When the S3 server refuses or cannot
# be reached, it stops with one message naming the settings to check.
set -eu

mkdir -p "${TMPDIR:-/data/tmp}"

python - <<'EOF'
import sys

from fione.config import get_settings
from fione.storage import StorageSetupError, prepare_storage

try:
    prepare_storage(get_settings())  # a no-op once the bucket exists
except StorageSetupError as e:
    sys.exit(str(e))  # the message on stderr, exit status 1
EOF

# Exactly one worker process, on purpose: the login throttle, the upload and password-hash
# limits, the one-time handoff of new API tokens and the job runner all live in the
# process's memory; several workers would each keep their own (and run the queue twice).
# Proxy headers are left to Fione's own FIONE_TRUST_PROXY setting.
exec uvicorn fione.api.app:create_app --factory \
    --host 0.0.0.0 --port 8080 --workers 1 --no-proxy-headers "$@"
