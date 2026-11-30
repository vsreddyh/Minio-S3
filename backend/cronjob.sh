#!/usr/bin/env bash
set -euo pipefail

# Nightly popularity tiering (issue #11): score every image from engagement
# and converge placement (hot -> S3 copy, cold -> MinIO only). Replaces the
# old blind mirror-all-then-purge. The worker never deletes from MinIO
# itself (out-of-band deletes aside, nothing it places ends up with no
# copy anywhere).
#
# cron does not inherit the container environment. The image entrypoint writes
# the variables this job needs to /etc/minio-sync.env.
if [[ -f /etc/minio-sync.env ]]; then
	# shellcheck disable=SC1091
	source /etc/minio-sync.env
fi

cd /app1
exec python3 -m app.tiering
