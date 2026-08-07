#!/usr/bin/env bash
# Build the oss-pipeline service image (deploy/Dockerfile).
# Usage: IMAGE=registry/oss-pipeline:tag ./scripts/build_image.sh
set -euo pipefail
cd "$(dirname "$0")/.."

IMAGE="${IMAGE:-oss-pipeline:latest}"
DOCKERFILE="deploy/Dockerfile"

echo "==> building $IMAGE (context: $PWD, dockerfile: $DOCKERFILE)"
docker build -f "$DOCKERFILE" -t "$IMAGE" .

echo "==> done: $IMAGE"
echo "    run: docker run --rm -d --name oss-pipeline \\"
echo "      -v \$PWD/download:/app/download -v \$PWD/merged:/app/merged \\"
echo "      -v \$PWD/archive:/app/archive -v \$PWD/work:/app/work \\"
echo "      -e TOS_AK=... -e TOS_SK=... -e OSS_RSYNC_TARGET=user@host:path \\"
echo "      $IMAGE"
